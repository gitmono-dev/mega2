import copy
import json
import re
import sqlite3
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
STAGE = Path(__file__).resolve().parents[2]
from deploy_local.py import pg_precheck as pg, secrets_mgr as sm


def _lock_do_for_query(lock_do):
    return lock_do.split('FOR rec IN\n', 1)[1].split('\n LOOP\n', 1)[0].strip()


def _eval_lock_for_query(lock_do, schemas, relations):
    conn = sqlite3.connect(':memory:')
    try:
        conn.execute('CREATE TABLE pg_namespace (oid INTEGER, nspname TEXT)')
        conn.execute('CREATE TABLE pg_class (oid INTEGER, relnamespace INTEGER, relname TEXT, relkind TEXT, relispopulated INTEGER)')
        for oid, nspname in schemas:
            conn.execute('INSERT INTO pg_namespace VALUES (?, ?)', (oid, nspname))
        for oid, relns, relname, relkind, pop in relations:
            conn.execute('INSERT INTO pg_class VALUES (?, ?, ?, ?, ?)', (oid, relns, relname, relkind, 1 if pop else 0))
        sql = _lock_do_for_query(lock_do).replace('pg_catalog.', '')
        sql = re.sub(r"(\S+)\s+!~\s+'\^pg_'", r"NOT (\1 LIKE 'pg\\_%' ESCAPE '\\')", sql)
        cur = conn.execute(sql)
        cols = [d[0] for d in cur.description]
        return [
            {col: (bool(val) if col == 'populated' else val) for col, val in zip(cols, row)}
            for row in cur.fetchall()
        ]
    finally:
        conn.close()


def _eval_lock_do_cond(cond, kind, populated):
    cond = ' '.join(cond.split())
    if cond == "rec.kind IN ('r', 'p')":
        return kind in ('r', 'p')
    if cond == "rec.kind = 'm' AND rec.populated":
        return kind == 'm' and populated
    if cond == "rec.kind = 'm'":
        return kind == 'm'
    raise AssertionError('unmodelled LOCK_DO branch condition: ' + cond)


def _lock_do_ops(lock_do, kind, populated):
    """Interpret the LOCK_DO loop body against one catalog row.

    PostgreSQL rejects `LOCK TABLE` on materialized views (relkind 'm'), and
    rejects `SELECT ... LIMIT 0` on unpopulated materialized views, so the
    simulation below needs the exact operations the shipped DO block would
    execute for that row.
    """
    body = lock_do.split(' LOOP\n', 1)[1].split('\n END LOOP;', 1)[0]
    ops = []
    in_if = False
    taken = False
    active = False
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith('IF '):
            in_if = True
            cond = line[3:-len(' THEN')]
            active = _eval_lock_do_cond(cond, kind, populated)
            taken = active
        elif line.startswith('ELSIF '):
            assert in_if
            if taken:
                active = False
            else:
                cond = line[len('ELSIF '):-len(' THEN')]
                active = _eval_lock_do_cond(cond, kind, populated)
                taken = active
        elif line == 'ELSE':
            assert in_if
            active = not taken
            taken = True
        elif line == 'END IF;':
            in_if = False
            taken = False
            active = False
        elif line.startswith(('EXECUTE format(', 'PERFORM ')):
            if not in_if or active:
                if line.startswith("EXECUTE format('LOCK TABLE "):
                    ops.append('LOCK')
                elif line.startswith("EXECUTE format('SELECT 1 FROM "):
                    ops.append('LIMIT0')
                elif line == 'PERFORM pg_catalog.pg_relation_size(rec.oid);':
                    ops.append('RELSIZE')
                else:
                    raise AssertionError('unmodelled LOCK_DO statement: ' + line)
        elif line:
            raise AssertionError('unmodelled LOCK_DO line: ' + line)
    return ops


_DL103_OIDS = {
    'control': 16385, 'reader': 16386, 'migrate': 16387, 'web_mig': 16388,
    'init': 16389, 'app': 16390, 'viewer': 16391, 'web': 16392, 'intruder': 16999,
}


def _dl85_role(role, **kw):
    row = dict(
        oid=_DL103_OIDS.setdefault(role, 16400 + len(_DL103_OIDS)),
        role=role, superuser=False, inherit=True, login=True,
        create_role=(role == 'control'), create_db=True, bypass_rls=False,
        connlimit=4, signal=(role == 'control'),
    )
    row.update(kw)
    return row


def _dl85_member(member, parent, admin=False, inherit=False, set_option=False):
    return dict(
        grantor_oid=_DL103_OIDS['control'], member=member, parent=parent,
        admin=admin, direct_inherit=inherit, direct_set=set_option,
        inherit=inherit, set_option=set_option,
    )


def _dl85_db(name, direct=(), grantees=(), **kw):
    d_oids = [_DL103_OIDS.setdefault(r, 16400 + len(_DL103_OIDS)) for r in direct]
    g_oids = [_DL103_OIDS.setdefault(r, 16400 + len(_DL103_OIDS)) for r in (grantees or direct)]
    row = dict(
        db=name, db_oid=1 if name == 'postgres' else 16400 + abs(hash(name)) % 500 + 1,
        owner='control', acl=['snapshot'] if name != 'postgres' else None, settings=[],
        datallowconn=True, datconnlimit=-1, public_connect=False,
        direct_oids=d_oids, grantee_oids=g_oids, active=[], dependencies=[],
    )
    row.update(kw)
    return row


def _dl85_acl(row):
    out = dict(row)
    out.setdefault('nspowner', _DL103_OIDS['control'])
    out.setdefault('nspoid', 2200 if out.get('schema', 'public') == 'public' else 2201)
    if out.get('relname') is not None:
        out.setdefault('kind', 'r')
        out.setdefault('reloid', 101)
    else:
        out.setdefault('kind', None)
        out.setdefault('reloid', None)
    return out


class ReadOnly:
    def __init__(self):
        self.calls = []
        self.prepared = []
        self.bad = None
        self.owner = False
        self.force = False
        self.bypass = True
        self.drift = None
        self.schema_name = 'public'
        self.table_names = ('first', 'a"b')
        self.existing_dbs = ('a', 'views')

    def _schemas(self, db):
        return [{'oid': 2200, 'schema': self.schema_name, 'allowed': self.bad != (db, 'schema')}]

    def _tables(self, db):
        return [
            dict(oid=101 + idx, nspoid=2200, schema=self.schema_name, name=name, kind='r', populated=True,
                 selectable=(name == 'first' or self.bad != (db, 'select')),
                 rls=True, force=self.force, bypass=self.bypass, owner=self.owner)
            for idx, name in enumerate(self.table_names)
        ]

    def __call__(self, url, db, sql, params=()):
        assert db in ('a', 'views', 'postgres')
        if isinstance(sql, (list, tuple)):
            assert not params and db != 'postgres'
            assert '//reader:' in url or '//control:' in url
            assert list(sql) == [pg.SCHEMA, pg.TABLES, pg.LOCK_DO, pg.SCHEMA, pg.TABLES]
            assert all('REVOKE' not in s and 'enable-row-security' not in s for s in sql)
            assert 'c.oid::int8 AS oid' in pg.TABLES and 'n.oid::int8 AS oid' in pg.SCHEMA
            assert 'LOCK TABLE %I.%I IN ACCESS SHARE MODE NOWAIT' in pg.LOCK_DO
            assert 'SELECT 1 FROM %I.%I LIMIT 0' in pg.LOCK_DO
            self.calls.append((db, list(sql)))
            pre_schemas = self._schemas(db)
            pre_tables = self._tables(db)
            if self.bad == (db, 'lock'):
                raise RuntimeError('sensitive driver diagnostics')
            post_schemas = self._schemas(db)
            post_tables = self._tables(db)
            if self.drift is not None:
                post_schemas, post_tables = self.drift(db, post_schemas, post_tables)
            return [pre_schemas, pre_tables, post_schemas, post_tables]
        assert sql.startswith(('SELECT', 'LOCK TABLE'))
        assert 'REVOKE' not in sql and 'enable-row-security' not in sql
        self.calls.append((db, sql))
        if 'pg_prepared_xacts' in sql:
            assert db == 'postgres' and '//control:' in url
            assert 'database = ANY(%s)' in sql and params == (['a', 'views'],)
            return [{'database': d, 'gid': 'synthetic'} for d in self.prepared if d in params[0]]
        if sql == sm.DB_SQL:
            assert db == 'postgres' and '//control:' in url and not params
            return [
                _dl85_db(name, direct=['control', 'reader', 'app', 'viewer'] if name != 'postgres' else [])
                for name in (*self.existing_dbs, 'postgres')
            ]
        assert not params and db != 'postgres'
        if 'has_database_privilege' in sql:
            assert '//control:' in url and "'CREATE'" in sql
            assert 'pg_has_role' not in sql and "'SET'" not in sql
            return [dict(create_db=self.bad != (db, 'create_db'))]
        raise AssertionError(sql)


class Exports(unittest.TestCase):
    def setUp(self):
        self.values = {'database.external_' + name + '_url': f'postgres://{user}:dummy@pg.invalid/{db}'
                       for name, user, db in
                       [('admin', 'control', 'postgres'), ('export', 'reader', 'postgres'),
                        ('mega2', 'app', 'a'), ('views', 'viewer', 'views')]}
        self.read = ReadOnly()

    def check(self, **kwargs):
        return pg.precheck(self.values, 'storage-only', self.read, **kwargs)

    def test_dl103_storage_requires_control_and_fallback(self):
        del self.values['database.external_export_url']
        seen_urls = []

        def read_with_urls(url, db, sql, params=()):
            seen_urls.append(url)
            return self.read(url, db, sql, params)

        pg.precheck(self.values, 'storage-only', read_with_urls)
        self.assertTrue(seen_urls)
        self.assertTrue(all('//control:' in u for u in seen_urls))
        del self.values['database.external_admin_url']
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_MISSING_ADMIN_URL$'):
            self.check()

    def test_dl103_all_databases_access_share_and_prepared_guard(self):
        self.check()
        tx_dbs = [db for db, sql in self.read.calls if isinstance(sql, list)]
        self.assertEqual(tx_dbs, ['a', 'views'])
        self.assertIn('pg_prepared_xacts', self.read.calls[-1][1])

    def test_dl103_missing_one_table_schema_lock_or_create(self):
        for key in ('select', 'schema', 'lock', 'create_db'):
            self.read.bad = ('views', key)
            with self.subTest(key=key), self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                self.check()

    def test_dl103_rls_owner_only_without_force(self):
        self.read.bypass = False
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self.check()
        self.read.owner = True
        self.check()
        self.read.force = True
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self.check()
        self.read.bypass = True
        self.check()

    def test_dl103_lock_failure_has_consistent_safe_error(self):
        def fail_lock(url, db, sql, params=()):
            if isinstance(sql, (list, tuple)) and pg.LOCK_DO in sql:
                raise sm.Refusal('PROBE_FAILED')
            return self.read(url, db, sql, params)
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            pg.precheck(self.values, 'storage-only', fail_lock)

    def test_dl103_materialized_view_access_and_web_database(self):
        self.values.update({'database.external_megaui_url': 'postgres://web:dummy@pg.invalid/site',
                            'database.external_migrator_url': 'postgres://migrate:dummy@pg.invalid/site',
                            'database.external_prebuilt': True})
        views = []

        def read(url, db, sql, params=()):
            if sql == pg.PREPARED:
                self.assertEqual(params, (['a', 'site', 'views'],))
                return []
            if sql == sm.DB_SQL:
                return [
                    _dl85_db(name, direct=['control', 'reader', 'migrate', 'app', 'viewer', 'web'])
                    for name in ('a', 'site', 'views', 'postgres')
                ]
            if isinstance(sql, (list, tuple)):
                self.assertIn('//reader:', url)
                self.assertEqual(list(sql), [pg.SCHEMA, pg.TABLES, pg.LOCK_DO, pg.SCHEMA, pg.TABLES])
                self.assertIn('SELECT 1 FROM %I.%I LIMIT 0', sql[2])
                self.assertIn("IF rec.kind IN ('r', 'p') THEN", sql[2])
                views.append(db)
                schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                tables = [dict(oid=301, nspoid=2200, schema='public', name='summary', kind='m', populated=True,
                               selectable=True, rls=False, force=False, bypass=False, owner=False)]
                return [schemas, tables, schemas, tables]
            return self.read(url, 'a' if db == 'site' else db, sql, params)

        pg.precheck(self.values, 'megaui', read)
        self.assertEqual(views, ['a', 'site', 'views'])

    def test_dl103_reject_partial_export(self):
        for flag in ('--enable-row-security', '--enable-row-sec', '--enable-row-security=1', '--e'):
            with self.subTest(flag=flag):
                self.read.calls.clear()
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self.check(dump_args=[flag])
                self.assertFalse(self.read.calls)
        self.check(dump_args=['--', '--schema=public', '--encoding=UTF8'])
        self.assertTrue(self.read.calls)

    def test_dl103_dump_args_single_use_iterator_and_scalar_rejected(self):
        self.read.calls.clear()
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self.check(dump_args=iter(['--enable-row-security']))
        self.assertFalse(self.read.calls)

        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self.check(dump_args=(arg for arg in ('--schema=public', '--enable-row-sec')))
        self.assertFalse(self.read.calls)

        for scalar in ('--schema=public', '', b'--schema=public', 123):
            with self.subTest(scalar=scalar):
                self.read.calls.clear()
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self.check(dump_args=scalar)
                self.assertFalse(self.read.calls)

        self.check(dump_args=iter(['--schema=public', '--encoding=UTF8']))
        self.assertTrue(self.read.calls)

    def test_dl103_prepared_xacts_block(self):
        self.read.prepared = ['views']
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self.check()

    def test_dl103_prelock_ddl_and_rls_drift_rejected(self):
        self.read.bypass = False
        self.read.owner = False

        def rls_drift(db, schemas, tables):
            if db == 'a':
                tables[0]['rls'] = True
                tables[0]['force'] = True
            return schemas, tables

        # Pre-lock state had rls=False (valid), but post-lock state drifted to FORCE RLS.
        orig_tables = self.read._tables

        def no_rls_pre(db):
            rows = orig_tables(db)
            for row in rows:
                row['rls'] = False
            return rows

        self.read._tables = no_rls_pre
        self.read.drift = rls_drift
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self.check()

        def oid_drift(db, schemas, tables):
            if db == 'a':
                tables[0]['oid'] = 9999
            return schemas, tables

        self.read.drift = oid_drift
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self.check()

        def schema_drift(db, schemas, tables):
            if db == 'views':
                schemas.append({'oid': 9998, 'schema': 'extra', 'allowed': True})
            return schemas, tables

        self.read.drift = schema_drift
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self.check()

    def test_dl103_unexpected_assertion_error_not_swallowed(self):
        def buggy_read(url, db, sql, params=()):
            raise AssertionError('unexpected fake invariant failure')

        with self.assertRaisesRegex(AssertionError, 'unexpected fake invariant failure'):
            pg.precheck(self.values, 'storage-only', buggy_read)

    def test_dl103_control_char_identifier_rejected(self):
        for bad_field in ('schema_name', 'table_names'):
            with self.subTest(bad_field=bad_field):
                self.read = ReadOnly()
                if bad_field == 'schema_name':
                    self.read.schema_name = 'bad\x01schema'
                else:
                    self.read.table_names = ('first', 'bad\nname')
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self.check()

    def test_dl103_pg_read_single_transaction_sql(self):
        psql_calls = []

        def fake_psql(url, db, sql, password=None):
            psql_calls.append((url, db, sql))
            if 'pg_prepared_xacts' in sql:
                return json.dumps([])
            if 'pg_catalog.pg_database' in sql:
                return json.dumps([
                    _dl85_db(name, direct=['control', 'reader', 'app', 'viewer'] if name != 'postgres' else [])
                    for name in ('a', 'views', 'postgres')
                ])
            if 'has_database_privilege' in sql:
                return json.dumps([{'create_db': True}])
            self.assertTrue(sql.startswith("BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY; SET LOCAL lock_timeout='2s'; SET LOCAL search_path=pg_catalog,public; "))
            self.assertTrue(sql.endswith('; ROLLBACK;'))
            self.assertIn('LOCK TABLE %I.%I IN ACCESS SHARE MODE NOWAIT', sql)
            self.assertIn('SELECT 1 FROM %I.%I LIMIT 0', sql)
            schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
            tables = [{'oid': 101, 'nspoid': 2200, 'schema': 'public', 'name': 't', 'kind': 'r', 'populated': True,
                       'selectable': True, 'rls': False, 'force': False, 'bypass': False, 'owner': False}]
            return '\n'.join(json.dumps(x) for x in (schemas, tables, schemas, tables))

        with patch.object(sm, 'psql', side_effect=fake_psql):
            pg.precheck(self.values, 'storage-only', sm.pg_read)

        tx_calls = [(db, sql) for _, db, sql in psql_calls if pg.LOCK_DO in sql]
        self.assertEqual([db for db, _ in tx_calls], ['a', 'views'])
        for _, sql in tx_calls:
            self.assertEqual(sql.count('BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY;'), 1)
            self.assertEqual(sql.count('ROLLBACK;'), 1)
            self.assertLess(sql.index(pg.LOCK_DO), sql.rindex('c.oid::int8 AS oid'))

        with patch.object(sm, 'psql', return_value=json.dumps([])):
            with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                pg.precheck(self.values, 'storage-only', sm.pg_read)

    def test_dl103_pg_read_overrides_repeatable_read_session_default(self):
        # Codex P1: when the export role defaults to REPEATABLE READ, pg_read must
        # force READ COMMITTED so post-lock SCHEMA/TABLES sees concurrently committed DDL.
        concurrent_ddl_committed = [False]

        def rr_session_psql(url, db, sql, password=None):
            if 'pg_prepared_xacts' in sql:
                return json.dumps([])
            if 'pg_catalog.pg_database' in sql:
                return json.dumps([
                    _dl85_db(name, direct=['control', 'reader', 'app', 'viewer'] if name != 'postgres' else [])
                    for name in ('a', 'views', 'postgres')
                ])
            if 'has_database_privilege' in sql:
                return json.dumps([{'create_db': True}])
            # Determine effective isolation level from the BEGIN prefix:
            header = sql.split(';', 1)[0].upper()
            read_committed = 'ISOLATION LEVEL READ COMMITTED' in header
            schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
            t1 = {'oid': 101, 'nspoid': 2200, 'schema': 'public', 'name': 't1', 'kind': 'r', 'populated': True,
                  'selectable': True, 'rls': False, 'force': False, 'bypass': False, 'owner': False}
            new_tbl = {'oid': 102, 'nspoid': 2200, 'schema': 'public', 'name': 'dl103_new', 'kind': 'r', 'populated': True,
                       'selectable': False, 'rls': False, 'force': False, 'bypass': False, 'owner': False}
            pre_tables = [t1]
            # Session B commits CREATE TABLE public.dl103_new before LOCK_DO runs in database 'a'.
            if db == 'a':
                concurrent_ddl_committed[0] = True
            # Under READ COMMITTED, post-lock statement gets a fresh snapshot and sees dl103_new.
            # Under REPEATABLE READ (default), the pre-lock snapshot freezes and hides dl103_new.
            post_tables = [t1, new_tbl] if (db == 'a' and concurrent_ddl_committed[0] and read_committed) else [t1]
            return '\n'.join(json.dumps(x) for x in (schemas, pre_tables, schemas, post_tables))

        with patch.object(sm, 'psql', side_effect=rr_session_psql):
            with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                pg.precheck(self.values, 'storage-only', sm.pg_read)
        self.assertTrue(concurrent_ddl_committed[0])

        # Verify our simulator indeed fails to detect the race if READ COMMITTED were absent.
        concurrent_ddl_committed[0] = False
        rows = rr_session_psql('postgres://reader:dummy@pg.invalid/a', 'a',
                               "BEGIN READ ONLY; SELECT 1; ROLLBACK;")
        decoded = [json.loads(line) for line in rows.splitlines()]
        self.assertEqual(decoded[1], decoded[3])

    def test_dl103_external_preflight_wiring_order_and_no_revoke(self):
        self.values['database.external_mega2_migrator_url'] = 'postgres://migrate:dummy@pg.invalid/a'
        calls = []

        def fake_read(url, db, sql, params=()):
            if isinstance(sql, (list, tuple)):
                for s in sql:
                    self.assertNotIn('REVOKE', s)
                calls.append(('dl103_tables', db))
                return self.read(url, db, sql, params)
            self.assertNotIn('REVOKE', sql)
            if sql == sm.ROLE_SQL:
                calls.append(('role', db))
                return [_dl85_role(r) for r in ('app', 'viewer', 'control', 'reader', 'migrate')]
            if sql == sm.MEMBER_SQL:
                calls.append(('member', db))
                return [_dl85_member('control', p, admin=True, inherit=False) for p in ('app', 'viewer')]
            if sql == sm.DB_SQL:
                calls.append(('db', db))
                return [_dl85_db(name, direct=['control', 'reader', 'migrate', 'app', 'viewer']
                                 if name in ('a', 'views') else [])
                        for name in ('a', 'views', 'postgres')]
            if sql == sm.ACL_SQL:
                calls.append(('acl', db))
                return [
                    _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': name,
                               'relacl': None, 'owner': 'control', 'kind': 'r',
                               'nspoid': 2200, 'reloid': 101 + idx})
                    for idx, name in enumerate(self.read.table_names)
                ]
            if sql == sm.DEFAULT_ACL_SQL:
                return []
            if sql == sm.CREATE_SQL:
                calls.append(('schema_create', db))
                return [{'allowed': True}]
            if sql == pg.RESTORE:
                calls.append(('dl103_restore', db))
                return self.read(url, db, sql, params)
            if sql == pg.PREPARED:
                calls.append(('dl103_prepared', db))
                return self.read(url, db, sql, params)
            raise AssertionError(sql)

        snapshot = sm.external_preflight(self.values, 'storage-only', fake_read)
        self.assertEqual(snapshot['statements'], [
            'REVOKE CONNECT ON DATABASE "a" FROM PUBLIC, "app", "viewer"',
            'REVOKE CONNECT ON DATABASE "views" FROM PUBLIC, "app", "viewer"',
        ])
        first_dl103 = next(i for i, (kind, _) in enumerate(calls) if kind.startswith('dl103_'))
        last_role = max(i for i, (kind, _) in enumerate(calls)
                        if not kind.startswith('dl103_') and i < first_dl103)
        last_restore = max(i for i, (kind, _) in enumerate(calls) if kind == 'dl103_restore')
        self.assertLess(last_role, first_dl103)
        self.assertEqual(calls[last_restore + 1:], [('db', 'postgres'), ('dl103_prepared', 'postgres')])

    def test_dl103_pg_read_multiline_json_agg_and_int8_oids(self):
        def agg(rows):
            return '[' + ', \n '.join(json.dumps(row, separators=(',', ':')) for row in rows) + ']'

        schemas = [
            {'oid': 2200, 'schema': 'public', 'allowed': True},
            {'oid': 2**31 + 42, 'schema': 'app_data', 'allowed': True},
        ]
        tables = [
            {'oid': 16390, 'nspoid': 2200, 'schema': 'public', 'name': 't1', 'kind': 'r', 'populated': True,
             'selectable': True, 'rls': False, 'force': False, 'bypass': False, 'owner': False},
            {'oid': 16395, 'nspoid': 2**31 + 42, 'schema': 'app_data', 'name': 'mv_unpop', 'kind': 'm', 'populated': False,
             'selectable': True, 'rls': False, 'force': False, 'bypass': False, 'owner': False},
        ]
        payload = '\n'.join((agg(schemas), agg(tables), agg(schemas), agg(tables))) + '\n'

        def fake_psql(url, db, sql, password=None):
            if 'pg_prepared_xacts' in sql:
                return '[]\n'
            if 'pg_catalog.pg_database' in sql:
                return json.dumps([
                    _dl85_db(name, direct=['control', 'reader', 'app', 'viewer'] if name != 'postgres' else [])
                    for name in ('a', 'views', 'postgres')
                ])
            if 'has_database_privilege' in sql:
                return '[{"create_db":true}]\n'
            self.assertIn('n.oid::int8 AS oid', sql)
            self.assertIn('c.oid::int8 AS oid', sql)
            return payload

        with patch.object(sm, 'psql', side_effect=fake_psql):
            pg.precheck(self.values, 'storage-only', sm.pg_read)

        # String OIDs (as produced by uncast to_json(oid)) must fail closed.
        bad_schema_oid = agg([dict(schemas[0], oid='2200'), schemas[1]])
        bad_table_oid = agg([dict(tables[0], oid='16390'), tables[1]])
        for bad_payload in (
            '\n'.join((bad_schema_oid, agg(tables), bad_schema_oid, agg(tables))),
            '\n'.join((agg(schemas), bad_table_oid, agg(schemas), bad_table_oid)),
        ):
            with patch.object(sm, 'psql', return_value=bad_payload):
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    pg.precheck(self.values, 'storage-only', sm.pg_read)

    def test_dl103_pg_read_rejects_trailing_garbage_and_truncated_json(self):
        def agg(rows):
            return '[' + ', \n '.join(json.dumps(row) for row in rows) + ']'

        schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True},
                   {'oid': 2201, 'schema': 'extra', 'allowed': True}]
        tables = [{'oid': 101, 'nspoid': 2200, 'schema': 'public', 'name': 't1', 'kind': 'r', 'populated': True,
                   'selectable': True, 'rls': False, 'force': False, 'bypass': False, 'owner': False},
                  {'oid': 102, 'nspoid': 2201, 'schema': 'extra', 'name': 't2', 'kind': 'r', 'populated': True,
                   'selectable': True, 'rls': False, 'force': False, 'bypass': False, 'owner': False}]
        valid = '\n'.join((agg(schemas), agg(tables), agg(schemas), agg(tables)))
        stmts = [pg.SCHEMA, pg.TABLES, pg.LOCK_DO, pg.SCHEMA, pg.TABLES]

        for label, bad in (
            ('trailing_garbage', valid + '\ntrailing'),
            ('inline_garbage', valid + 'garbage'),
            ('no_whitespace_concat', '[][][][]'),
            ('truncated', valid[:-4]),
            ('extra_statement', valid + '\n[]'),
            ('missing_statement', '\n'.join((agg(schemas), agg(tables), agg(schemas)))),
        ):
            with self.subTest(label=label):
                with patch.object(sm, 'psql', return_value=bad):
                    with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                        sm.pg_read(self.values['database.external_export_url'], 'a', stmts)
                with patch.object(sm, 'psql', return_value=bad):
                    with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                        pg.precheck(self.values, 'storage-only', sm.pg_read)

    def test_dl103_unpopulated_materialized_view_skips_limit_zero(self):
        self.assertIn('c.relispopulated AS populated', pg.TABLES)
        self.assertIn('c.relispopulated AS populated', pg.LOCK_DO)
        self.assertIn(
            "LOOP\n"
            "  IF rec.kind IN ('r', 'p') THEN\n"
            "   EXECUTE format('LOCK TABLE %I.%I IN ACCESS SHARE MODE NOWAIT', rec.schema, rec.name);\n"
            "  ELSIF rec.kind = 'm' AND rec.populated THEN\n"
            "   EXECUTE format('SELECT 1 FROM %I.%I LIMIT 0', rec.schema, rec.name);\n"
            "  ELSIF rec.kind = 'm' THEN\n"
            "   PERFORM pg_catalog.pg_relation_size(rec.oid);\n"
            "  END IF;\n"
            " END LOOP;",
            pg.LOCK_DO,
        )
        self.assertNotIn('ELSE\n', pg.LOCK_DO)
        self.assertEqual(_lock_do_ops(pg.LOCK_DO, 'r', True), ['LOCK'])
        self.assertEqual(_lock_do_ops(pg.LOCK_DO, 'p', True), ['LOCK'])
        self.assertEqual(_lock_do_ops(pg.LOCK_DO, 'm', True), ['LIMIT0'])
        self.assertEqual(_lock_do_ops(pg.LOCK_DO, 'm', False), ['RELSIZE'])

        lock_catalog_schemas = [
            (11, 'pg_catalog'),
            (99, 'pg_temp_1'),
            (12000, 'information_schema'),
            (2200, 'public'),
            (2201, 'analytics'),
        ]
        lock_catalog_rels = [
            (10, 11, 'pg_authid', 'r', True),
            (11, 99, 'pg_temp_tbl', 'r', True),
            (12, 12000, 'sql_features', 'r', True),
            (299, 2200, 'plain', 'r', True),
            (300, 2200, 'part', 'p', True),
            (301, 2200, 'mv_pop', 'm', True),
            (302, 2200, 'mv_unpop', 'm', False),
            (303, 2200, 'v_ignored', 'v', True),
            (304, 2201, 'non_pub_tbl', 'r', True),
        ]
        self.assertEqual(
            [r['oid'] for r in _eval_lock_for_query(pg.LOCK_DO, lock_catalog_schemas, lock_catalog_rels)],
            [299, 300, 301, 302, 304],
        )
        executed_ops = []
        held_locks = set()
        drift_unpop = [False]

        def sim_psql(url, db, sql, password=None):
            if 'pg_prepared_xacts' in sql:
                return json.dumps([])
            if 'pg_catalog.pg_database' in sql:
                return json.dumps([
                    _dl85_db(name, direct=['control', 'reader', 'app', 'viewer'] if name != 'postgres' else [])
                    for name in ('a', 'views', 'postgres')
                ])
            if 'has_database_privilege' in sql:
                return json.dumps([{'create_db': True}])
            self.assertIn(pg.LOCK_DO, sql)
            # Model PostgreSQL: LOCK TABLE is rejected outright for relkind 'm',
            # SELECT ... LIMIT 0 fails on unpopulated matviews, pg_relation_size
            # acquires AccessShareLock without scanning rows, and any exclusive
            # lock held by another session makes NOWAIT / LIMIT 0 / pg_relation_size fail.
            lock_rows = _eval_lock_for_query(pg.LOCK_DO, lock_catalog_schemas, lock_catalog_rels)
            self.assertEqual([r['oid'] for r in lock_rows], [299, 300, 301, 302, 304])
            for row in lock_rows:
                schema, name, kind, populated = row['schema'], row['name'], row['kind'], row['populated']
                for op in _lock_do_ops(pg.LOCK_DO, kind, populated):
                    if op == 'LOCK' and kind == 'm':
                        raise RuntimeError('cannot lock relation "%s" because it is a materialized view' % name)
                    if op == 'LIMIT0' and kind == 'm' and not populated:
                        raise RuntimeError('materialized view "%s" has not been populated' % name)
                    executed_ops.append((db, op, schema, name))
                    if (db, name) in held_locks:
                        raise sm.Refusal('PROBE_FAILED')
            schemas = [
                {'oid': 2200, 'schema': 'public', 'allowed': True},
                {'oid': 2201, 'schema': 'analytics', 'allowed': True},
            ]
            pre_tables = [
                dict(oid=301, nspoid=2200, schema='public', name='mv_pop', kind='m', populated=True,
                     selectable=True, rls=False, force=False, bypass=False, owner=False),
                dict(oid=302, nspoid=2200, schema='public', name='mv_unpop', kind='m', populated=False,
                     selectable=True, rls=False, force=False, bypass=False, owner=False),
            ]
            post_tables = [
                dict(oid=301, nspoid=2200, schema='public', name='mv_pop', kind='m', populated=True,
                     selectable=True, rls=False, force=False, bypass=False, owner=False),
                dict(oid=302, nspoid=2200, schema='public', name='mv_unpop', kind='m',
                     populated=(True if (drift_unpop[0] and db == 'views') else False),
                     selectable=True, rls=False, force=False, bypass=False, owner=False),
            ]
            return '\n'.join(json.dumps(x) for x in (schemas, pre_tables, schemas, post_tables))

        # Success path: only relkind 'r'/'p' receive LOCK TABLE; populated matview runs
        # SELECT ... LIMIT 0; unpopulated matview runs pg_relation_size (AccessShareLock)
        # and passes when uncontended without population drift.
        with patch.object(sm, 'psql', side_effect=sim_psql):
            pg.precheck(self.values, 'storage-only', sm.pg_read)
        self.assertIn(('a', 'LOCK', 'plain')[:2] + ('public', 'plain'), executed_ops)
        self.assertIn(('a', 'LOCK', 'public', 'part'), executed_ops)
        self.assertIn(('a', 'LOCK', 'analytics', 'non_pub_tbl'), executed_ops)
        self.assertIn(('a', 'LIMIT0', 'public', 'mv_pop'), executed_ops)
        self.assertIn(('a', 'RELSIZE', 'public', 'mv_unpop'), executed_ops)
        self.assertNotIn(('a', 'LOCK', 'public', 'mv_pop'), executed_ops)
        self.assertNotIn(('a', 'LOCK', 'public', 'mv_unpop'), executed_ops)
        self.assertNotIn(('a', 'LIMIT0', 'public', 'mv_unpop'), executed_ops)
        self.assertEqual([op for op in executed_ops if op[1] == 'LOCK' and op[3].startswith('mv_')], [])

        # An exclusive lock held on an unpopulated materialized view must refuse preflight.
        executed_ops.clear()
        held_locks.add(('views', 'mv_unpop'))
        with patch.object(sm, 'psql', side_effect=sim_psql):
            with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                pg.precheck(self.values, 'storage-only', sm.pg_read)
        self.assertIn(('views', 'RELSIZE', 'public', 'mv_unpop'), executed_ops)

        # Population drift (unpopulated -> populated) between pre-lock and post-lock snapshots refuses.
        held_locks.clear()
        drift_unpop[0] = True
        with patch.object(sm, 'psql', side_effect=sim_psql):
            with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                pg.precheck(self.values, 'storage-only', sm.pg_read)
        drift_unpop[0] = False

        # Missing or non-bool populated field in TABLES snapshot must fail closed.
        for bad_pop in (None, 'false', 0):
            orig_tables = self.read._tables
            self.read._tables = lambda db, val=bad_pop: [dict(r, populated=val) for r in orig_tables(db)]
            with self.subTest(bad_pop=bad_pop), self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                self.check()
            self.read._tables = orig_tables

        # Contention on a populated materialized view (SELECT ... LIMIT 0) still refuses preflight.
        held_locks.add(('views', 'mv_pop'))
        with patch.object(sm, 'psql', side_effect=sim_psql):
            with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                pg.precheck(self.values, 'storage-only', sm.pg_read)

        # Contention on an ordinary table still refuses preflight.
        executed_ops.clear()
        held_locks.clear()
        held_locks.add(('views', 'plain'))
        with patch.object(sm, 'psql', side_effect=sim_psql):
            with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                pg.precheck(self.values, 'storage-only', sm.pg_read)

    def test_dl103_absent_database_still_bound_in_prepared_guard(self):
        # Codex P1: a managed database sampled as absent is skipped for per-database probes
        # but must stay bound into the cluster-wide pg_prepared_xacts filter.
        values = dict(self.values)
        for key, role, db in [('megaui', 'web', 'site'), ('migrator', 'migrate', 'site'),
                              ('db_init_admin', 'control', 'postgres')]:
            values['database.external_' + key + '_url'] = f'postgres://{role}:dummy@pg.invalid/{db}'
        values['database.external_prebuilt'] = False
        bindings = []
        probed = []

        def read(url, db, sql, params=()):
            if sql == pg.PREPARED:
                bindings.append(params)
                return [{'database': 'site', 'gid': 'pending'}] if 'site' in params[0] else []
            if isinstance(sql, (list, tuple)):
                probed.append(db)
            return self.read(url, db, sql, params)

        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            pg.precheck(values, 'megaui', read, absent_dbs=['site'])
        self.assertEqual(bindings, [(['a', 'site', 'views'],)])
        self.assertEqual(probed, ['a', 'views'])

        # Without the pending transaction the same topology passes and still binds the absent database.
        def read_no_pending(url, db, sql, params=()):
            if sql == pg.PREPARED:
                bindings.append(params)
                return []
            if isinstance(sql, (list, tuple)):
                probed.append(db)
            return self.read(url, db, sql, params)

        bindings.clear()
        probed.clear()
        pg.precheck(values, 'megaui', read_no_pending, absent_dbs=['site'])
        self.assertEqual(bindings, [(['a', 'site', 'views'],)])
        self.assertEqual(probed, ['a', 'views'])

    def test_dl103_verify_external_preserves_lock_state_and_role_precheck(self):
        values = dict(self.values, **{
            'deployment.mode': 'storage-only',
            'database.external_mega2_migrator_url': 'postgres://migrate:dummy@pg.invalid/a',
        })
        psql_calls = []

        def fake_psql(url, db, sql, password=None):
            psql_calls.append((url, db, sql))
            if pg.LOCK_DO in sql:
                schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                tables = [{'oid': 101, 'nspoid': 2200, 'schema': 'public', 'name': 'first', 'kind': 'r', 'populated': True,
                           'selectable': True, 'rls': False, 'force': False, 'bypass': False, 'owner': False}]
                return '\n'.join(json.dumps(x) for x in (schemas, tables, schemas, tables))
            if '__dl85_batch__' in sql:
                doc = {}
                if 'pg_roles' in sql:
                    doc['roles'] = [_dl85_role(r) for r in ('app', 'viewer', 'control', 'reader', 'migrate')]
                if 'pg_auth_members' in sql:
                    doc['members'] = [_dl85_member('control', p, admin=True, inherit=False) for p in ('app', 'viewer')]
                if 'pg_database' in sql:
                    doc['dbs'] = [_dl85_db(name, direct=['control', 'reader', 'migrate', 'app', 'viewer'] if name in ('a', 'views') else []) for name in ('a', 'views', 'postgres')]
                if 'nspacl' in sql:
                    doc['acl'] = [_dl85_acl({'schema': 'public', 'nspacl': ['app=UC/control'], 'relname': 'first', 'relacl': ['app=r/control'], 'owner': 'control', 'kind': 'r'})]
                if 'pg_default_acl' in sql:
                    doc['default_acl'] = []
                return json.dumps(doc)
            if 'pg_roles' in sql:
                return json.dumps([_dl85_role(r) for r in ('app', 'viewer', 'control', 'reader', 'migrate')])
            if 'pg_auth_members' in sql:
                return json.dumps([_dl85_member('control', p, admin=True, inherit=False) for p in ('app', 'viewer')])
            if 'pg_database' in sql:
                return json.dumps([_dl85_db(name, direct=['control', 'reader', 'migrate', 'app', 'viewer'] if name in ('a', 'views') else []) for name in ('a', 'views', 'postgres')])
            if 'nspacl' in sql and 'relacl' in sql:
                return json.dumps([_dl85_acl({'schema': 'public', 'nspacl': ['app=UC/control'],
                                              'relname': 'first', 'relacl': ['app=r/control'], 'owner': 'control', 'kind': 'r'})])
            if 'has_schema_privilege' in sql:
                return json.dumps([{'allowed': True}])
            if 'SELECT current_database()' in sql:
                return json.dumps([{'current_database': db}])
            if 'pg_prepared_xacts' in sql:
                return json.dumps([])
            if 'has_database_privilege' in sql:
                return json.dumps([{'create_db': True}])
            raise AssertionError(sql)

        with patch.object(sm, 'psql', side_effect=fake_psql), \
             patch.object(sm, 'publish', side_effect=AssertionError('must not publish')):
            verified = sm.verify_external(values)
        self.assertEqual(verified['external_pg_lock_state']['orig_managed_db_acl'],
                         {'a': ['snapshot'], 'views': ['snapshot']})
        self.assertEqual(verified['role_precheck']['statements'], [
            'REVOKE CONNECT ON DATABASE "a" FROM PUBLIC, "app", "viewer"',
            'REVOKE CONNECT ON DATABASE "views" FROM PUBLIC, "app", "viewer"',
        ])
        lock_calls = [(url, db, sql) for url, db, sql in psql_calls if pg.LOCK_DO in sql]
        self.assertEqual([db for _, db, _ in lock_calls], ['a', 'views'])
        self.assertTrue(all('//reader:' in url and sql.startswith('BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY;')
                            for url, _, sql in lock_calls))
        restore_calls = [(url, db, sql) for url, db, sql in psql_calls if 'has_database_privilege' in sql]
        self.assertEqual([db for _, db, _ in restore_calls], ['a', 'views'])
        self.assertTrue(all('//control:' in url for url, _, _ in restore_calls))
        last_url, last_db, last_sql = psql_calls[-1]
        self.assertIn('//control:', last_url)
        self.assertEqual(last_db, 'postgres')
        self.assertIn('pg_prepared_xacts', last_sql)

    def test_dl103_tables_missing_or_mismatched_schema_refused(self):
        # Codex P2-1: a returned table whose schema is absent from SCHEMA (or not allowed),
        # or a SCHEMA response missing 'public' (including 4 empty arrays), must fail closed,
        # while an allowed 'public' schema containing zero tables remains valid.
        self.read._schemas = lambda db: []
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self.check()

        self.read._tables = lambda db: []
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self.check()

        self.read = ReadOnly()
        self.read._schemas = lambda db: [{'oid': 2201, 'schema': 'other', 'allowed': True}]
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self.check()

        self.read._schemas = lambda db: [{'oid': 2200, 'schema': 'public', 'allowed': True}]
        self.read._tables = lambda db: []
        self.check()

    def test_dl103_absent_site_created_during_export_refused(self):
        # Codex R8 P1: non-prebuilt site absent for both role_precheck DB_SQL reads,
        # then appearing in the catalog during the first export batch for 'a' with an
        # unreadable table and no prepared xacts, must refuse rather than omitting site
        # from the proposed fence.
        values = dict(self.values)
        for key, role, db in [('mega2_migrator', 'migrate', 'a'),
                              ('megaui', 'web', 'site'),
                              ('migrator', 'web_mig', 'site'),
                              ('db_init_admin', 'control', 'postgres')]:
            values['database.external_' + key + '_url'] = f'postgres://{role}:dummy@pg.invalid/{db}'
        values['database.external_prebuilt'] = False

        site_present = [False]
        db_reads = [0]
        probed_export = []
        probed_restore = []
        prepared_bindings = []

        def make_read(appear_at_export):
            site_present[0] = False
            db_reads[0] = 0
            probed_export.clear()
            probed_restore.clear()
            prepared_bindings.clear()

            def read(url, db, sql, params=()):
                if sql == sm.ROLE_SQL:
                    return [_dl85_role(r) for r in ('app', 'viewer', 'web', 'control', 'reader', 'migrate', 'web_mig')]
                if sql == sm.MEMBER_SQL:
                    return [_dl85_member('control', p, admin=True, inherit=False) for p in ('app', 'viewer', 'web')]
                if sql == sm.DB_SQL:
                    db_reads[0] += 1
                    names = ['a', 'views', 'postgres']
                    if site_present[0]:
                        names.insert(1, 'site')
                    return [
                        _dl85_db(name, direct=['control', 'reader', 'migrate', 'web_mig', 'app', 'viewer', 'web']
                                 if name != 'postgres' else [])
                        for name in names
                    ]
                if sql == sm.ACL_SQL:
                    return [
                        _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 'first',
                                   'relacl': None, 'owner': 'control', 'kind': 'r'}),
                    ]
                if sql == sm.DEFAULT_ACL_SQL:
                    return []
                if sql == sm.CREATE_SQL:
                    return [{'allowed': True}]
                if isinstance(sql, (list, tuple)):
                    probed_export.append(db)
                    if appear_at_export and db == 'a':
                        site_present[0] = True
                    schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                    tables = [dict(oid=101, nspoid=2200, schema='public', name='first', kind='r', populated=True,
                                   selectable=(db != 'site'), rls=False, force=False, bypass=False, owner=False)]
                    return [schemas, tables, schemas, tables]
                if sql == pg.RESTORE:
                    probed_restore.append(db)
                    return [{'create_db': True}]
                if sql == pg.PREPARED:
                    prepared_bindings.append(params)
                    return []
                raise AssertionError(sql)

            return read

        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            sm.external_preflight(values, 'megaui', make_read(True), absent_dbs=['site'])
        self.assertEqual(db_reads[0], 3)
        self.assertEqual(probed_export, ['a', 'views'])
        self.assertEqual(probed_restore, ['a', 'views'])
        self.assertEqual(prepared_bindings, [])

        # Direct pg.precheck call also catches site appearing during export batches.
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            pg.precheck(values, 'megaui', make_read(True), absent_dbs=['site'])

        # When site stays absent throughout the post-export DB inventory recheck,
        # preflight passes and still binds all managed dbs (including site) in 2PC check.
        snapshot = sm.external_preflight(values, 'megaui', make_read(False), absent_dbs=['site'])
        self.assertEqual(snapshot['absent_dbs'], ['site'])
        self.assertEqual(prepared_bindings, [(['a', 'site', 'views'],)])

    def test_dl103_empty_export_contradicting_admin_inventory_and_excluded_kinds(self):
        # Codex R8 P2-1: admin ACL inventory saw public.first, while views export batch
        # returns 4 empty JSON arrays (or public schema with 0 tables). Must refuse.
        values = dict(self.values, **{
            'deployment.mode': 'storage-only',
            'database.external_mega2_migrator_url': 'postgres://migrate:dummy@pg.invalid/a',
        })

        def run_verify(views_batch_payload, acl_rows):
            def fake_psql(url, db, sql, password=None):
                if pg.LOCK_DO in sql:
                    if db == 'views':
                        return views_batch_payload
                    schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                    tables = [{'oid': 101, 'nspoid': 2200, 'schema': 'public', 'name': 'first', 'kind': 'r', 'populated': True,
                               'selectable': True, 'rls': False, 'force': False, 'bypass': False, 'owner': False}]
                    return '\n'.join(json.dumps(x) for x in (schemas, tables, schemas, tables))
                if '__dl85_batch__' in sql:
                    doc = {}
                    if 'pg_roles' in sql:
                        doc['roles'] = [_dl85_role(r) for r in ('app', 'viewer', 'control', 'reader', 'migrate')]
                    if 'pg_auth_members' in sql:
                        doc['members'] = [_dl85_member('control', p, admin=True, inherit=False) for p in ('app', 'viewer')]
                    if 'pg_database' in sql:
                        doc['dbs'] = [_dl85_db(name, direct=['control', 'reader', 'migrate', 'app', 'viewer'] if name in ('a', 'views') else []) for name in ('a', 'views', 'postgres')]
                    if 'nspacl' in sql:
                        doc['acl'] = [_dl85_acl(r) for r in acl_rows] if db == 'views' else [_dl85_acl({'schema': 'public', 'nspacl': ['app=UC/control'], 'relname': 'first', 'relacl': ['app=r/control'], 'owner': 'control'})]
                    if 'pg_default_acl' in sql:
                        doc['default_acl'] = []
                    return json.dumps(doc)
                if 'pg_roles' in sql:
                    return json.dumps([_dl85_role(r) for r in ('app', 'viewer', 'control', 'reader', 'migrate')])
                if 'pg_auth_members' in sql:
                    return json.dumps([_dl85_member('control', p, admin=True, inherit=False) for p in ('app', 'viewer')])
                if 'pg_database' in sql:
                    return json.dumps([_dl85_db(name, direct=['control', 'reader', 'migrate', 'app', 'viewer'] if name in ('a', 'views') else []) for name in ('a', 'views', 'postgres')])
                if 'nspacl' in sql and 'relacl' in sql:
                    if db == 'views':
                        return json.dumps([_dl85_acl(r) for r in acl_rows])
                    return json.dumps([_dl85_acl({'schema': 'public', 'nspacl': ['app=UC/control'],
                                                  'relname': 'first', 'relacl': ['app=r/control'], 'owner': 'control'})])
                if 'has_schema_privilege' in sql:
                    return json.dumps([{'allowed': True}])
                if 'SELECT current_database()' in sql:
                    return json.dumps([{'current_database': db}])
                if 'pg_prepared_xacts' in sql:
                    return json.dumps([])
                if 'has_database_privilege' in sql:
                    return json.dumps([{'create_db': True}])
                raise AssertionError(sql)

            with patch.object(sm, 'psql', side_effect=fake_psql), \
                 patch.object(sm, 'publish', side_effect=AssertionError('must not publish')):
                return sm.verify_external(values)

        admin_public_first = [{'schema': 'public', 'nspacl': ['app=UC/control'],
                               'relname': 'first', 'relacl': ['app=r/control'], 'owner': 'control', 'kind': 'r'}]
        empty_4 = '\n'.join('[]' for _ in range(4))
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_verify(empty_4, admin_public_first)

        pub_only = json.dumps([{'oid': 2200, 'schema': 'public', 'allowed': True}])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_verify('\n'.join((pub_only, '[]', pub_only, '[]')), admin_public_first)

        # Excluded relation kinds (views 'v', sequences 'S', indexes 'i') in admin ACL_SQL
        # do not require matching TABLES rows, and empty public schema remains valid.
        self.assertIn('c.relkind AS kind', sm.ACL_SQL)
        excluded_only_acls = [
            {'schema': 'public', 'nspacl': ['app=UC/control'], 'relname': 'v_only',
             'relacl': None, 'owner': 'control', 'kind': 'v'},
            {'schema': 'public', 'nspacl': ['app=UC/control'], 'relname': 's_only',
             'relacl': None, 'owner': 'control', 'kind': 'S'},
            {'schema': 'public', 'nspacl': ['app=UC/control'], 'relname': 'idx_only',
             'relacl': None, 'owner': 'control', 'kind': 'i'},
        ]
        run_verify('\n'.join((pub_only, '[]', pub_only, '[]')), excluded_only_acls)
        empty_public_acl = [{'schema': 'public', 'nspacl': ['app=UC/control'],
                             'relname': None, 'relacl': None, 'owner': None, 'kind': None}]
        run_verify('\n'.join((pub_only, '[]', pub_only, '[]')), empty_public_acl)

    def test_dl103_schema_tables_prepared_sql_semantics(self):
        # Claude P1-1: evaluate the shipped pg.SCHEMA, pg.TABLES, and pg.PREPARED SQL strings
        # against an in-memory SQLite catalog so SQL-level predicates and column mappings are pinned.
        def eval_sql(sql, *, export_role='reader', roles, schemas, relations,
                     schema_privs, table_privs, prepared=(), params=()):
            conn = sqlite3.connect(':memory:')
            try:
                conn.execute('CREATE TABLE pg_roles (oid INTEGER, rolname TEXT, rolbypassrls INTEGER)')
                conn.execute('CREATE TABLE pg_namespace (oid INTEGER, nspname TEXT, nspowner INTEGER)')
                conn.execute(
                    'CREATE TABLE pg_class (oid INTEGER, relnamespace INTEGER, relname TEXT, relkind TEXT,'
                    ' relispopulated INTEGER, relrowsecurity INTEGER, relforcerowsecurity INTEGER, relowner INTEGER)'
                )
                conn.execute('CREATE TABLE pg_prepared_xacts (database TEXT, gid TEXT)')
                for oid, rolname, bypass in roles:
                    conn.execute('INSERT INTO pg_roles VALUES (?, ?, ?)', (oid, rolname, 1 if bypass else 0))
                for oid, nspname, nspowner in schemas:
                    conn.execute('INSERT INTO pg_namespace VALUES (?, ?, ?)', (oid, nspname, nspowner))
                for oid, relns, relname, relkind, pop, rls, force, owner in relations:
                    conn.execute(
                        'INSERT INTO pg_class VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                        (oid, relns, relname, relkind, 1 if pop else 0,
                         1 if rls else 0, 1 if force else 0, owner),
                    )
                for db_name, gid in prepared:
                    conn.execute('INSERT INTO pg_prepared_xacts VALUES (?, ?)', (db_name, gid))

                schema_priv_set = set(schema_privs)
                table_priv_set = set(table_privs)
                conn.create_function('current_user', 0, lambda: export_role)
                conn.create_function(
                    'has_schema_privilege', 3,
                    lambda role, nsp_oid, priv: (role, nsp_oid, priv) in schema_priv_set,
                )
                conn.create_function(
                    'has_table_privilege', 3,
                    lambda role, rel_oid, priv: (role, rel_oid, priv) in table_priv_set,
                )

                sqlite_sql = sql.replace('pg_catalog.', '').replace('::int8', '')
                sqlite_sql = re.sub(r'\bcurrent_user\b(?!\s*\()', 'current_user()', sqlite_sql)
                sqlite_sql = re.sub(r"(\S+)\s+!~\s+'\^pg_'", r"NOT (\1 LIKE 'pg\\_%' ESCAPE '\\')", sqlite_sql)
                sqlite_params = ()
                if 'ANY(%s)' in sqlite_sql:
                    self.assertEqual(len(params), 1)
                    sqlite_sql = re.sub(
                        r'(\S+)\s*=\s*ANY\(%s\)',
                        r'\1 IN (SELECT value FROM json_each(?))',
                        sqlite_sql,
                    )
                    sqlite_params = (json.dumps(list(params[0])),)
                else:
                    self.assertFalse(params)

                cur = conn.execute(sqlite_sql, sqlite_params)
                cols = [d[0] for d in cur.description]
                bool_cols = {'allowed', 'populated', 'selectable', 'rls', 'force', 'bypass', 'owner'}
                rows = []
                for raw in cur.fetchall():
                    row = {}
                    for col, val in zip(cols, raw):
                        row[col] = bool(val) if col in bool_cols else val
                    rows.append(row)
                return rows
            finally:
                conn.close()

        base_schemas = [
            (11, 'pg_catalog', 10),
            (99, 'pg_temp_1', 10),
            (12000, 'information_schema', 10),
            (2200, 'public', 1),
            (2201, 'extra', 1),
        ]

        def run_catalog(*, bypass=False, relations=None, schema_privs=None,
                        table_privs=None, prepared=(), mode='storage-only',
                        values=None, absent_dbs=()):
            roles = [(1, 'control', False), (2, 'reader', bypass), (3, 'app', False)]
            if relations is None:
                relations = [
                    (10, 11, 'pg_authid', 'r', True, False, False, 1),
                    (11, 99, 'pg_temp_tbl', 'r', True, False, False, 1),
                    (12, 12000, 'sql_features', 'r', True, False, False, 1),
                    (101, 2200, 't_plain', 'r', True, False, False, 3),
                    (102, 2200, 't_part', 'p', True, False, False, 3),
                    (103, 2200, 'mv_pop', 'm', True, False, False, 3),
                    (104, 2200, 'v_ignored', 'v', True, False, False, 3),
                    (105, 2201, 't_extra', 'r', True, False, False, 3),
                ]
            if schema_privs is None:
                schema_privs = {('reader', 2200, 'USAGE'), ('reader', 2201, 'USAGE')}
            if table_privs is None:
                table_privs = {('reader', 101, 'SELECT'), ('reader', 102, 'SELECT'),
                               ('reader', 103, 'SELECT'), ('reader', 105, 'SELECT')}

            def eval_read(url, db, sql, params=()):
                if isinstance(sql, (list, tuple)):
                    self.assertEqual(list(sql), [pg.SCHEMA, pg.TABLES, pg.LOCK_DO, pg.SCHEMA, pg.TABLES])
                    s_rows = eval_sql(sql[0], roles=roles, schemas=base_schemas, relations=relations,
                                      schema_privs=schema_privs, table_privs=table_privs)
                    t_rows = eval_sql(sql[1], roles=roles, schemas=base_schemas, relations=relations,
                                      schema_privs=schema_privs, table_privs=table_privs)
                    lock_rows = eval_sql(_lock_do_for_query(sql[2]), roles=roles, schemas=base_schemas,
                                         relations=relations, schema_privs=schema_privs, table_privs=table_privs)
                    self.assertEqual([r['oid'] for r in lock_rows], [r['oid'] for r in t_rows])
                    s_post = eval_sql(sql[3], roles=roles, schemas=base_schemas, relations=relations,
                                      schema_privs=schema_privs, table_privs=table_privs)
                    t_post = eval_sql(sql[4], roles=roles, schemas=base_schemas, relations=relations,
                                      schema_privs=schema_privs, table_privs=table_privs)
                    return [s_rows, t_rows, s_post, t_post]
                if sql == pg.RESTORE:
                    return [{'create_db': True}]
                if sql == sm.DB_SQL:
                    db_names = ['a', 'views', 'postgres'] if mode != 'megaui' else ['a', 'site', 'views', 'postgres']
                    return [
                        _dl85_db(name)
                        for name in db_names if name not in absent_dbs
                    ]
                if sql == pg.PREPARED:
                    return eval_sql(sql, roles=roles, schemas=base_schemas, relations=relations,
                                    schema_privs=schema_privs, table_privs=table_privs,
                                    prepared=prepared, params=params)
                raise AssertionError(sql)

            return pg.precheck(values or self.values, mode, eval_read, absent_dbs=absent_dbs)

        # Direct column-mapping & system-schema exclusion verification.
        direct_roles = [(1, 'control', False), (2, 'reader', False), (3, 'app', False)]
        direct_rels = [
            (10, 11, 'pg_authid', 'r', True, False, False, 1),
            (11, 99, 'pg_temp_tbl', 'r', True, False, False, 1),
            (12, 12000, 'sql_features', 'r', True, False, False, 1),
            (101, 2200, 't_owned_rls', 'r', True, True, False, 2),
            (102, 2200, 'mv_unpop', 'm', False, False, False, 3),
        ]
        self.assertEqual(
            eval_sql(pg.SCHEMA, roles=direct_roles, schemas=base_schemas, relations=direct_rels,
                     schema_privs={('reader', 2200, 'USAGE'), ('reader', 2201, 'USAGE')}, table_privs=set()),
            [{'oid': 2200, 'schema': 'public', 'allowed': True},
             {'oid': 2201, 'schema': 'extra', 'allowed': True}],
        )
        self.assertEqual(
            [r['oid'] for r in eval_sql(_lock_do_for_query(pg.LOCK_DO), roles=direct_roles,
                                        schemas=base_schemas, relations=direct_rels,
                                        schema_privs=set(), table_privs=set())],
            [101, 102],
        )
        self.assertEqual(
            eval_sql(pg.TABLES, roles=direct_roles, schemas=base_schemas, relations=direct_rels,
                     schema_privs={('reader', 2200, 'USAGE')},
                     table_privs={('reader', 101, 'SELECT'), ('reader', 102, 'INSERT')}),
            [
                {'oid': 101, 'nspoid': 2200, 'schema': 'public', 'name': 't_owned_rls', 'kind': 'r', 'populated': True,
                 'selectable': True, 'rls': True, 'force': False, 'bypass': False, 'owner': True},
                {'oid': 102, 'nspoid': 2200, 'schema': 'public', 'name': 'mv_unpop', 'kind': 'm', 'populated': False,
                 'selectable': False, 'rls': False, 'force': False, 'bypass': False, 'owner': False},
            ],
        )

        # Positive: system schemas excluded, USAGE (without CREATE) and SELECT (without INSERT) suffice,
        # unselectable relkind 'v' ignored, and unrelated database B in pg_prepared_xacts does not block.
        run_catalog(prepared=[('unrelated_b', 'tx_b')])

        # SCHEMA USAGE vs CREATE: CREATE alone without USAGE refuses.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_catalog(schema_privs={('reader', 2200, 'CREATE')})

        # TABLES SELECT vs INSERT: INSERT alone without SELECT refuses.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_catalog(table_privs={('reader', 101, 'INSERT'), ('reader', 102, 'SELECT'),
                                     ('reader', 103, 'SELECT'), ('reader', 105, 'SELECT')})

        # Materialized view (relkind 'm') missing SELECT refuses.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_catalog(table_privs={('reader', 101, 'SELECT'), ('reader', 102, 'SELECT'), ('reader', 105, 'SELECT')})

        # RLS checks: non-owner without BYPASSRLS refuses (both force=False and force=True),
        # owner with force=True refuses, owner with force=False passes, and BYPASSRLS=True passes.
        rls_non_owner_noforce = [(101, 2200, 't_rls', 'r', True, True, False, 3)]
        rls_non_owner_force = [(101, 2200, 't_rls', 'r', True, True, True, 3)]
        rls_owner_force = [(101, 2200, 't_rls', 'r', True, True, True, 2)]
        rls_owner_noforce = [(101, 2200, 't_rls', 'r', True, True, False, 2)]
        for bad_rels in (rls_non_owner_noforce, rls_non_owner_force, rls_owner_force):
            with self.subTest(bad_rels=bad_rels), \
                    self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                run_catalog(bypass=False, relations=bad_rels, table_privs={('reader', 101, 'SELECT')})
        run_catalog(bypass=False, relations=rls_owner_noforce, table_privs={('reader', 101, 'SELECT')})
        run_catalog(bypass=True, relations=rls_non_owner_force, table_privs={('reader', 101, 'SELECT')})

        # PREPARED guard: managed db pending transaction refuses; absent managed db still blocks via ANY(%s).
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_catalog(prepared=[('a', 'tx_a')])

        megaui_vals = dict(self.values)
        for key, role, db in [('megaui', 'web', 'site'), ('migrator', 'migrate', 'site'),
                              ('db_init_admin', 'control', 'postgres')]:
            megaui_vals['database.external_' + key + '_url'] = f'postgres://{role}:dummy@pg.invalid/{db}'
        megaui_vals['database.external_prebuilt'] = False
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_catalog(prepared=[('site', 'tx_site')], mode='megaui',
                        values=megaui_vals, absent_dbs=['site'])

    def test_dl103_post_export_database_catalog_reread_refused(self):
        # Claude P2-1: the post-export DB_SQL re-read must refuse catalog drift.
        expected = {
            name: _dl85_db(name, direct=['control', 'reader', 'app', 'viewer'] if name != 'postgres' else [])
            for name in ('a', 'views', 'postgres')
        }
        reads = {'db': 0}

        def drifted(url, db, sql, params=()):
            if sql == sm.DB_SQL:
                reads['db'] += 1
                rows = [dict(row) for row in expected.values()]
                if reads['db'] >= 1:
                    rows[0] = dict(rows[0], direct_oids=list(rows[0]['direct_oids']) + [_DL103_OIDS['intruder']])
                return rows
            return self.read(url, db, sql, params)

        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            pg.precheck(self.values, 'storage-only', drifted, expected_dbs=expected)
        self.assertGreaterEqual(reads['db'], 1)

    def test_dl103_same_name_replacement_and_reloid_drift_refused(self):
        # Codex P1: replacing public.first (kind='r', reloid=101) between admin ACL_SQL and
        # export TABLES with either (a) a populated matview (kind='m') of the same name or
        # (b) a recreated table of the same name with a new reloid must refuse EXTERNAL_PG_CATALOG_CHANGED.
        self.assertIn('n.oid::bigint AS nspoid', sm.ACL_SQL)
        self.assertIn('c.oid::bigint AS reloid', sm.ACL_SQL)
        self.assertIn('c.relnamespace::int8 AS nspoid', pg.TABLES)

        def run_case(*, export_kind='r', export_oid=101, export_nspoid=2200,
                     admin_acl_override=None, export_schema_oid=2200, empty_export=False):
            def read(url, db, sql, params=()):
                if sql == sm.ROLE_SQL:
                    return [_dl85_role(r) for r in ('app', 'viewer', 'control', 'reader')]
                if sql == sm.MEMBER_SQL:
                    return [_dl85_member('control', p, admin=True, inherit=False) for p in ('app', 'viewer')]
                if sql == sm.DB_SQL:
                    return [_dl85_db(name, direct=['control', 'reader', 'app', 'viewer']
                                     if name in ('a', 'views') else [])
                            for name in ('a', 'views', 'postgres')]
                if sql == sm.ACL_SQL:
                    if admin_acl_override is not None and db == 'a':
                        return copy.deepcopy(admin_acl_override)
                    return [_dl85_acl({
                        'schema': 'public', 'nspacl': None, 'relname': 'first',
                        'relacl': None, 'owner': 'control', 'kind': 'r',
                        'nspoid': 2200, 'reloid': 101,
                    })]
                if sql == sm.DEFAULT_ACL_SQL:
                    return []
                if sql == sm.CREATE_SQL:
                    return [{'allowed': True}]
                if isinstance(sql, (list, tuple)):
                    s_oid = export_schema_oid if db == 'a' else 2200
                    schemas = [{'oid': s_oid, 'schema': 'public', 'allowed': True}]
                    if empty_export and db == 'a':
                        return [schemas, [], schemas, []]
                    t_oid, t_kind, t_nsp = (
                        (export_oid, export_kind, export_nspoid)
                        if db == 'a' else (101, 'r', 2200)
                    )
                    tables = [dict(
                        oid=t_oid, nspoid=t_nsp, schema='public', name='first', kind=t_kind,
                        populated=True, selectable=True, rls=False, force=False, bypass=False, owner=False,
                    )]
                    return [schemas, tables, schemas, tables]
                if sql == pg.RESTORE:
                    return [{'create_db': True}]
                if sql == pg.PREPARED:
                    return []
                raise AssertionError(sql)

            return sm.external_preflight(self.values, 'storage-only', read)

        self.assertEqual(run_case()['statements'], [
            'REVOKE CONNECT ON DATABASE "a" FROM PUBLIC, "app", "viewer"',
            'REVOKE CONNECT ON DATABASE "views" FROM PUBLIC, "app", "viewer"',
        ])

        # (a) Same-name table (kind='r') replaced by populated matview (kind='m'), even keeping oid=101.
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            run_case(export_kind='m', export_oid=101)

        # (b) Same-name table recreated with a new reloid (102 vs 101), keeping kind='r'.
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            run_case(export_kind='r', export_oid=102)

        # Codex R54 P2-1: empty (and excluded-only) public schema replaced (oid 2200 -> 3300) refuses
        # EXTERNAL_PG_CATALOG_CHANGED, while unchanged empty public (oid 2200 -> 2200) passes.
        empty_pub = [_dl85_acl({'schema': 'public', 'nspacl': None, 'relname': None,
                                'relacl': None, 'owner': None, 'kind': None, 'nspoid': 2200, 'reloid': None})]
        self.assertEqual(
            run_case(admin_acl_override=empty_pub, export_schema_oid=2200, empty_export=True)['statements'],
            ['REVOKE CONNECT ON DATABASE "a" FROM PUBLIC, "app", "viewer"',
             'REVOKE CONNECT ON DATABASE "views" FROM PUBLIC, "app", "viewer"'],
        )
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            run_case(admin_acl_override=empty_pub, export_schema_oid=3300, empty_export=True)
        excl_pub = [_dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 'v_only',
                               'relacl': None, 'owner': 'control', 'kind': 'v', 'nspoid': 2200, 'reloid': 501})]
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            run_case(admin_acl_override=excl_pub, export_schema_oid=3300, empty_export=True)

        # Codex R56 P2-2: duplicate schema names or duplicate schema OIDs in SCHEMA snapshots
        # must be rejected instead of overwriting dict keys and hiding a conflicting OID.
        dup_name_schemas = [dict(schema='public', oid=n, allowed=True) for n in (2100, 2200)]
        dup_name_acl = [dict(schema='public', nspowner=_DL103_OIDS['control'], nspacl=None,
                             relname=None, relacl=None, owner=None, kind=None, nspoid=2200, reloid=None)]
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            pg.check_tables(lambda *_: [dup_name_schemas, [], dup_name_schemas, []],
                            'unused', 'a', expected_acl=dup_name_acl)
        dup_oid_schemas = [
            dict(schema='public', oid=2200, allowed=True),
            dict(schema='extra', oid=2200, allowed=True),
        ]
        dup_oid_acl = [
            dict(schema=name, nspowner=_DL103_OIDS['control'], nspacl=None,
                 relname=None, relacl=None, owner=None, kind=None, nspoid=2200, reloid=None)
            for name in ('public', 'extra')
        ]
        valid_two_schema_acl = [
            dict(schema='public', nspowner=_DL103_OIDS['control'], nspacl=None,
                 relname=None, relacl=None, owner=None, kind=None, nspoid=2200, reloid=None),
            dict(schema='extra', nspowner=_DL103_OIDS['control'], nspacl=None,
                 relname=None, relacl=None, owner=None, kind=None, nspoid=2201, reloid=None),
        ]
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_UNREADABLE$'):
            pg._expected_inventory(dup_oid_acl)
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            pg.check_tables(lambda *_: [dup_oid_schemas, [], dup_oid_schemas, []],
                            'unused', 'a', expected_acl=valid_two_schema_acl)

        # Codex R54 P2-2 + Claude R54 P2-3: omitting kind (or reloid/nspoid) on a named relation
        # refuses EXTERNAL_PG_CATALOG_UNREADABLE instead of silently disabling OID checks.
        missing_kind_row = [{
            'schema': 'public', 'nspowner': _DL103_OIDS['control'], 'nspacl': None,
            'relname': 'first', 'relacl': None, 'owner': 'control', 'nspoid': 2200, 'reloid': 101,
        }]
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_UNREADABLE$'):
            run_case(admin_acl_override=missing_kind_row, export_oid=102)
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_UNREADABLE$'):
            pg.check_tables(
                lambda u, d, q, p=(): [[{'oid': 2200, 'schema': 'public', 'allowed': True}],
                                       [dict(oid=102, nspoid=2200, schema='public', name='first', kind='r',
                                             populated=True, selectable=True, rls=False, force=False,
                                             bypass=False, owner=False)],
                                       [{'oid': 2200, 'schema': 'public', 'allowed': True}],
                                       [dict(oid=102, nspoid=2200, schema='public', name='first', kind='r',
                                             populated=True, selectable=True, rls=False, force=False,
                                             bypass=False, owner=False)]],
                'postgres://reader:x@pg.invalid/a', 'a', expected_acl=missing_kind_row,
            )

        # Claude R54 P2-1 (M37 guard): malformed table row whose nspoid disagrees with its schema oid refuses.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_case(export_nspoid=3300, export_schema_oid=2200)

    def test_dl103_external_preflight_third_db_sql_drift_refused(self):
        # Claude P2-1: production-path sm.external_preflight passes expected_dbs=instances
        # into pg_precheck.precheck; drift on the 3rd DB_SQL read (drifted direct_oids or a
        # dropped existing DB) must refuse EXTERNAL_PG_CATALOG_CHANGED.
        for drift_mode in ('none', 'direct_oids', 'dropped_db'):
            db_reads = [0]

            def read(url, db, sql, params=(), mode=drift_mode):
                if sql == sm.ROLE_SQL:
                    return [_dl85_role(r) for r in ('app', 'viewer', 'control', 'reader')]
                if sql == sm.MEMBER_SQL:
                    return [_dl85_member('control', p, admin=True, inherit=False) for p in ('app', 'viewer')]
                if sql == sm.DB_SQL:
                    db_reads[0] += 1
                    rows = [
                        _dl85_db(name, direct=['control', 'reader', 'app', 'viewer']
                                 if name in ('a', 'views') else [])
                        for name in ('a', 'views', 'postgres')
                    ]
                    if db_reads[0] == 3:
                        if mode == 'direct_oids':
                            rows[0] = dict(rows[0], direct_oids=list(rows[0]['direct_oids']) + [_DL103_OIDS['intruder']])
                        elif mode == 'dropped_db':
                            rows = [row for row in rows if row['db'] != 'views']
                    return rows
                if sql == sm.ACL_SQL:
                    return [_dl85_acl({
                        'schema': 'public', 'nspacl': None, 'relname': 'first',
                        'relacl': None, 'owner': 'control', 'kind': 'r',
                        'nspoid': 2200, 'reloid': 101,
                    })]
                if sql == sm.DEFAULT_ACL_SQL:
                    return []
                if sql == sm.CREATE_SQL:
                    return [{'allowed': True}]
                if isinstance(sql, (list, tuple)):
                    schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                    tables = [dict(
                        oid=101, nspoid=2200, schema='public', name='first', kind='r',
                        populated=True, selectable=True, rls=False, force=False, bypass=False, owner=False,
                    )]
                    return [schemas, tables, schemas, tables]
                if sql == pg.RESTORE:
                    return [{'create_db': True}]
                if sql == pg.PREPARED:
                    return []
                raise AssertionError(sql)

            with self.subTest(drift_mode=drift_mode):
                if drift_mode == 'none':
                    snap = sm.external_preflight(self.values, 'storage-only', read)
                    self.assertEqual(snap['statements'], [
                        'REVOKE CONNECT ON DATABASE "a" FROM PUBLIC, "app", "viewer"',
                        'REVOKE CONNECT ON DATABASE "views" FROM PUBLIC, "app", "viewer"',
                    ])
                else:
                    with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
                        sm.external_preflight(self.values, 'storage-only', read)
                self.assertEqual(db_reads[0], 3)

    def test_dl103_malformed_schema_only_acl_row_rejected(self):
        # Claude R55 P2-2: M37 guard requires schema-only rows (relname is None) to have null
        # relacl/owner/kind/reloid, and relation rows (relname is not None) to have valid kind/reloid.
        base_schema_row = {
            'schema': 'public', 'nspowner': 16385, 'nspacl': None, 'nspoid': 2200,
            'relname': None, 'relacl': None, 'owner': None, 'kind': None, 'reloid': None,
        }
        self.assertEqual(len(sm._acl_catalog([base_schema_row])), 1)
        for field, bad_val in (
            ('relacl', ['app=r/control']),
            ('owner', 'control'),
            ('kind', 'r'),
            ('reloid', 101),
        ):
            with self.subTest(schema_only_bad=field):
                row = dict(base_schema_row, **{field: bad_val})
                with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_UNREADABLE$'):
                    sm._acl_catalog([row])

        base_rel_row = {
            'schema': 'public', 'nspowner': 16385, 'nspacl': None, 'nspoid': 2200,
            'relname': 't', 'relacl': None, 'owner': 'control', 'kind': 'r', 'reloid': 101,
        }
        for field, bad_val in (
            ('relname', ''),
            ('kind', None),
            ('kind', 1),
            ('reloid', None),
            ('reloid', 0),
            ('reloid', True),
        ):
            with self.subTest(relation_bad=field, bad_val=bad_val):
                row = dict(base_rel_row, **{field: bad_val})
                with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_UNREADABLE$'):
                    sm._acl_catalog([row])
