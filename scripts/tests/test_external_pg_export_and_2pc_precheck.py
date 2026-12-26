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
        self.sequences = None
        self.server_version_num = 160000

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
        assert sql.startswith(('SELECT', 'WITH RECURSIVE', 'LOCK TABLE'))
        assert 'REVOKE' not in sql and 'enable-row-security' not in sql
        self.calls.append((db, sql))
        if 'pg_prepared_xacts' in sql:
            assert db == 'postgres' and '//control:' in url
            assert 'database = ANY(%s)' in sql and params == (['a', 'views'],)
            return [{'database': d, 'gid': 'synthetic'} for d in self.prepared if d in params[0]]
        if sql == pg.SERVER_VERSION:
            assert db == 'postgres' and '//control:' in url and not params
            return [{'server_version_num': self.server_version_num}]
        if sql == sm.DB_SQL:
            assert db == 'postgres' and '//control:' in url and not params
            return [
                _dl85_db(name, direct=['control', 'reader', 'app', 'viewer'] if name != 'postgres' else [])
                for name in (*self.existing_dbs, 'postgres')
            ]
        if sql == sm.MEMBER_SQL:
            assert db == 'postgres' and '//control:' in url and not params
            return [
                _dl85_member('control', p, admin=True, inherit=False)
                for p in ('reader', 'app', 'viewer')
            ]
        assert not params and db != 'postgres'
        if 'has_database_privilege' in sql:
            assert '//control:' in url and "'CREATE'" in sql
            assert 'pg_has_role' in sql and "'SET'" in sql and "'MEMBER'" in sql and "'USAGE'" in sql
            assert 'aclexplode' in sql and 'server_version_num' in sql
            assert 'has_schema_privilege' in sql and 'LEFT JOIN pg_catalog.pg_class' in sql
            assert 'pg_catalog.pg_proc' in sql and 'pg_catalog.pg_default_acl' in sql
            assert 'pg_catalog.pg_type' in sql and 'pg_catalog.pg_largeobject_metadata' in sql
            assert 'pg_catalog.pg_depend' in sql
            assert 'has_foreign_data_wrapper_privilege' in sql and 'srv.srvfdw' in sql
            assert 'pg_catalog.pg_foreign_table' in sql and 'has_server_privilege' in sql
            assert 'aclexplode(col.attacl)' in sql and 'NOT col.attisdropped' in sql
            return [dict(create_db=self.bad != (db, 'create_db'),
                         owners=self.bad != (db, 'owners'),
                         acl=self.bad != (db, 'acl'),
                         no_large_objects=self.bad != (db, 'large_objects'),
                         default_acls=[])]
        if 'has_sequence_privilege' in sql:
            assert '//reader:' in url or '//control:' in url
            assert "'SELECT'" in sql and "'USAGE'" in sql
            if self.sequences is not None:
                return _eval_sequences_sql(
                    'reader',
                    schemas=[(2200, self.schema_name, 'control')],
                    relations=self.sequences.get(db, ()) if isinstance(self.sequences, dict) else self.sequences,
                )
            return [dict(schema=self.schema_name, name='s1',
                         usage=self.bad != (db, 'usage'),
                         selectable=self.bad != (db, 'sequence'))]
        raise AssertionError(sql)


def _aclitem_list(entries):
    if entries is None:
        return None
    priv_chars = {'USAGE': 'U', 'SELECT': 'r', 'CREATE': 'C', 'INSERT': 'a', 'UPDATE': 'w', 'DELETE': 'd'}
    items = []
    for entry in entries:
        grantee = entry.get('grantee', 'app')
        grantor = entry['grantor']
        chars = ''.join(priv_chars.get(p, 'r') for p in (entry.get('privs') or ('SELECT',)))
        if entry.get('grant_option'):
            chars += '*'
        items.append(f'{grantee}={chars}/{grantor}')
    return items


def _eval_restore_sql(db, *, role_grants, schemas, relations, schema_create=(),
                      schema_create_revoked=(), db_create=('control',),
                      db_owner='control', db_acl=None, server_version_num='160000',
                      columns=(), routines=(), types=(), default_acls=(),
                      large_objects=(), depends=(), fdws=(), foreign_servers=(),
                      foreign_tables=(), event_triggers=(), publications=(),
                      publication_namespaces=(), publication_rels=(),
                      languages=(), statistics_ext=(), collations=(),
                      conversions=(), operators=(), opclasses=(),
                      opfamilies=(), ts_configs=(), ts_dicts=(),
                      ts_parsers=(), ts_templates=(), access_methods=(),
                      indexes=(), inherits=(), rules=(), triggers=(),
                      constraints=(),
                      descriptions=(), seclabels=(), shdescriptions=(),
                      shseclabels=(), attrdefs=(), user_mappings=(),
                      fdw_usage=None, server_usage=None, language_usage=None,
                      role_memberships=(), deps=(), init_privs=()):
    conn = sqlite3.connect(':memory:')
    db_oid = 16384
    db_create_roles = set(db_create)
    try:
        conn.execute('CREATE TABLE pg_database (oid INTEGER, datname TEXT, datdba TEXT, datacl TEXT)')
        conn.execute('CREATE TABLE pg_namespace (oid INTEGER, nspname TEXT, nspowner TEXT, nspacl TEXT)')
        conn.execute('CREATE TABLE pg_class (oid INTEGER, relnamespace INTEGER, relname TEXT, relkind TEXT, relowner TEXT, relacl TEXT, reltype INTEGER, relispartition INTEGER DEFAULT 0)')
        conn.execute('CREATE TABLE pg_inherits (inhrelid INTEGER, inhparent INTEGER)')
        conn.execute('CREATE TABLE pg_rewrite (oid INTEGER, ev_class INTEGER, rulename TEXT, ev_type TEXT)')
        conn.execute('CREATE TABLE pg_constraint (oid INTEGER, conrelid INTEGER, contypid INTEGER, conname TEXT, convalidated INTEGER)')
        conn.execute('CREATE TABLE pg_trigger (oid INTEGER, tgrelid INTEGER, tgisinternal INTEGER)')
        conn.execute('CREATE TABLE pg_index (indexrelid INTEGER, indrelid INTEGER)')
        conn.execute('CREATE TABLE pg_attribute (attrelid INTEGER, attname TEXT, attnum INTEGER, attisdropped INTEGER, attacl TEXT)')
        conn.execute('CREATE TABLE pg_proc (oid INTEGER, pronamespace INTEGER, proname TEXT, proowner TEXT, proacl TEXT, prolang INTEGER, prokind TEXT, proleakproof INTEGER DEFAULT 0, prosupport INTEGER DEFAULT 0)')
        conn.execute('CREATE TABLE pg_type (oid INTEGER, typnamespace INTEGER, typname TEXT, typrelid INTEGER, typarray INTEGER, typowner TEXT, typacl TEXT, typtype TEXT)')
        conn.execute('CREATE TABLE pg_default_acl (oid INTEGER, defaclrole TEXT, defaclnamespace INTEGER, defaclobjtype TEXT, defaclacl TEXT)')
        conn.execute('CREATE TABLE pg_init_privs (objoid INTEGER, classoid TEXT, objsubid INTEGER, privtype TEXT, initprivs TEXT)')
        conn.execute('CREATE TABLE pg_largeobject_metadata (oid INTEGER, lomowner TEXT, lomacl TEXT)')
        conn.execute('CREATE TABLE pg_depend (classid TEXT, objid INTEGER, deptype TEXT, refclassid TEXT DEFAULT NULL, refobjid INTEGER DEFAULT NULL)')
        conn.execute('CREATE TABLE pg_description (objoid INTEGER, classoid TEXT, objsubid INTEGER, description TEXT)')
        conn.execute('CREATE TABLE pg_seclabel (objoid INTEGER, classoid TEXT, objsubid INTEGER, provider TEXT, label TEXT)')
        conn.execute('CREATE TABLE pg_shdescription (objoid INTEGER, classoid TEXT, description TEXT)')
        conn.execute('CREATE TABLE pg_shseclabel (objoid INTEGER, classoid TEXT, provider TEXT, label TEXT)')
        conn.execute('CREATE TABLE pg_attrdef (oid INTEGER, adrelid INTEGER, adnum INTEGER, adbin TEXT)')
        conn.execute('CREATE TABLE pg_foreign_data_wrapper (oid INTEGER, fdwname TEXT, fdwowner TEXT, fdwacl TEXT)')
        conn.execute('CREATE TABLE pg_foreign_server (oid INTEGER, srvname TEXT, srvowner TEXT, srvacl TEXT, srvfdw INTEGER)')
        conn.execute('CREATE TABLE pg_foreign_table (ftrelid INTEGER, ftserver INTEGER)')
        conn.execute('CREATE TABLE pg_user_mapping (oid INTEGER, umuser INTEGER, umserver INTEGER)')
        conn.execute(
            'CREATE VIEW pg_user_mappings AS '
            'SELECT um.oid AS umid, s.oid AS srvid, s.srvname AS srvname, '
            'um.umuser AS umuser, '
            "CASE WHEN um.umuser = 0 THEN 'public' ELSE um.umuser END AS usename "
            'FROM pg_user_mapping um JOIN pg_foreign_server s ON s.oid = um.umserver'
        )
        conn.execute('CREATE TABLE pg_event_trigger (oid INTEGER, evtname TEXT, evtowner TEXT)')
        conn.execute('CREATE TABLE pg_publication (oid INTEGER, pubname TEXT, pubowner TEXT, puballtables INTEGER)')
        conn.execute('CREATE TABLE pg_publication_rel (oid INTEGER, prpubid INTEGER, prrelid INTEGER)')
        if int(server_version_num) >= 150000:
            conn.execute('CREATE TABLE pg_publication_namespace (oid INTEGER, pnpubid INTEGER, pnnspid INTEGER)')
        else:
            assert not publication_namespaces, 'PG <= 14 has no pg_publication_namespace'
        conn.execute('CREATE TABLE pg_language (oid INTEGER, lanname TEXT, lanowner TEXT, lanacl TEXT, lanpltrusted INTEGER)')
        conn.execute('CREATE TABLE pg_ts_parser (oid INTEGER, prsnamespace INTEGER, prsname TEXT)')
        conn.execute('CREATE TABLE pg_ts_template (oid INTEGER, tmplnamespace INTEGER, tmplname TEXT)')
        conn.execute('CREATE TABLE pg_am (oid INTEGER, amname TEXT)')
        conn.execute('CREATE TABLE pg_statistic_ext (oid INTEGER, stxnamespace INTEGER, stxname TEXT, stxowner TEXT, stxrelid INTEGER)')
        default_stx_relid = relations[0][0] if relations else None
        for item in statistics_ext:
            stxrelid = item[4] if len(item) > 4 else default_stx_relid
            conn.execute('INSERT INTO pg_statistic_ext VALUES (?, ?, ?, ?, ?)',
                         (item[0], item[1], item[2], item[3], stxrelid))
            conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)', ('pg_statistic_ext', item[0], 'n'))
        schema_obj_tables = (
            ('pg_collation', 'collnamespace', 'collname', 'collowner', collations),
            ('pg_conversion', 'connamespace', 'conname', 'conowner', conversions),
            ('pg_operator', 'oprnamespace', 'oprname', 'oprowner', operators),
            ('pg_opclass', 'opcnamespace', 'opcname', 'opcowner', opclasses),
            ('pg_opfamily', 'opfnamespace', 'opfname', 'opfowner', opfamilies),
            ('pg_ts_config', 'cfgnamespace', 'cfgname', 'cfgowner', ts_configs),
            ('pg_ts_dict', 'dictnamespace', 'dictname', 'dictowner', ts_dicts),
        )
        for tbl, ns_col, name_col, owner_col, rows in schema_obj_tables:
            conn.execute(f'CREATE TABLE {tbl} (oid INTEGER, {ns_col} INTEGER, {name_col} TEXT, {owner_col} TEXT)')
            for item in rows:
                conn.execute(f'INSERT INTO {tbl} VALUES (?, ?, ?, ?)', item[:4])
                conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)', (tbl, item[0], 'n'))
        for indexrelid, indrelid in indexes:
            conn.execute('INSERT INTO pg_index VALUES (?, ?)', (indexrelid, indrelid))
        for inhrelid, inhparent in inherits:
            conn.execute('INSERT INTO pg_inherits VALUES (?, ?)', (inhrelid, inhparent))
        for idx, item in enumerate(rules, start=1):
            if len(item) >= 4:
                rw_oid, ev_class, rulename, ev_type = item[:4]
            else:
                rw_oid, (ev_class, rulename, ev_type) = 19000 + idx, item[:3]
            conn.execute('INSERT INTO pg_rewrite VALUES (?, ?, ?, ?)',
                         (rw_oid, ev_class, rulename, ev_type))
        for item in constraints:
            con_oid, conrelid, contypid = item[:3]
            conname = item[3] if len(item) > 3 else f'con_{con_oid}'
            convalidated = 1 if len(item) <= 4 else (None if item[4] is None else (1 if item[4] else 0))
            conn.execute('INSERT INTO pg_constraint VALUES (?, ?, ?, ?, ?)',
                         (con_oid, conrelid, contypid, conname, convalidated))
        for item in triggers:
            tg_oid, tgrelid = item[:2]
            tgisinternal = 1 if (len(item) > 2 and item[2]) else 0
            conn.execute('INSERT INTO pg_trigger VALUES (?, ?, ?)', (tg_oid, tgrelid, tgisinternal))
            conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)', ('pg_trigger', tg_oid, 'n'))
        for item in descriptions:
            objoid, classoid = item[:2]
            objsubid = item[2] if len(item) > 2 else 0
            description = item[3] if len(item) > 3 else 'comment'
            conn.execute('INSERT INTO pg_description VALUES (?, ?, ?, ?)',
                         (objoid, classoid.replace('pg_catalog.', ''), objsubid, description))
        for item in seclabels:
            objoid, classoid = item[:2]
            objsubid = item[2] if len(item) > 2 else 0
            provider = item[3] if len(item) > 3 else 'selinux'
            label = item[4] if len(item) > 4 else 'lbl'
            conn.execute('INSERT INTO pg_seclabel VALUES (?, ?, ?, ?, ?)',
                         (objoid, classoid.replace('pg_catalog.', ''), objsubid, provider, label))
        for item in shdescriptions:
            objoid = item[0]
            classoid = item[1] if len(item) > 1 else 'pg_database'
            description = item[2] if len(item) > 2 else 'db comment'
            conn.execute('INSERT INTO pg_shdescription VALUES (?, ?, ?)',
                         (objoid, classoid.replace('pg_catalog.', ''), description))
        for item in shseclabels:
            objoid = item[0]
            classoid = item[1] if len(item) > 1 else 'pg_database'
            provider = item[2] if len(item) > 2 else 'selinux'
            label = item[3] if len(item) > 3 else 'lbl'
            conn.execute('INSERT INTO pg_shseclabel VALUES (?, ?, ?, ?)',
                         (objoid, classoid.replace('pg_catalog.', ''), provider, label))
        for item in attrdefs:
            ad_oid, adrelid = item[:2]
            adnum = item[2] if len(item) > 2 else 1
            adbin = item[3] if len(item) > 3 else 'default_expr'
            conn.execute('INSERT INTO pg_attrdef VALUES (?, ?, ?, ?)',
                         (ad_oid, adrelid, adnum, adbin))
        conn.execute('INSERT INTO pg_database VALUES (?, ?, ?, ?)',
                     (db_oid, db, db_owner, json.dumps(db_acl) if db_acl is not None else None))
        for item in schemas:
            oid, nspname, nspowner = item[:3]
            nspacl = item[3] if len(item) > 3 else None
            conn.execute('INSERT INTO pg_namespace VALUES (?, ?, ?, ?)',
                         (oid, nspname, nspowner, json.dumps(nspacl) if nspacl is not None else None))
        for item in relations:
            oid, relns, relname, relkind, relowner = item[:5]
            relacl = item[5] if len(item) > 5 else None
            reltype = item[6] if len(item) > 6 else 0
            relispartition = 1 if (len(item) > 7 and item[7]) else 0
            conn.execute('INSERT INTO pg_class VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                         (oid, relns, relname, relkind, relowner, json.dumps(relacl) if relacl is not None else None, reltype, relispartition))
            conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)', ('pg_class', oid, 'n'))
        for item in columns:
            attrelid, attname, attnum, attisdropped = item[:4]
            attacl = item[4] if len(item) > 4 else None
            conn.execute('INSERT INTO pg_attribute VALUES (?, ?, ?, ?, ?)',
                         (attrelid, attname, attnum, 1 if attisdropped else 0,
                          json.dumps(attacl) if attacl is not None else None))
        for item in routines:
            oid, prons, proname, proowner = item[:4]
            proacl = item[4] if len(item) > 4 else None
            prolang = item[5] if len(item) > 5 else 14
            prokind = item[6] if len(item) > 6 else 'f'
            proleakproof = 1 if (len(item) > 7 and item[7]) else 0
            prosupport = int(item[8]) if (len(item) > 8 and item[8] is not None) else 0
            conn.execute('INSERT INTO pg_proc VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                         (oid, prons, proname, proowner, json.dumps(proacl) if proacl is not None else None,
                          prolang, prokind, proleakproof, prosupport))
            conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)', ('pg_proc', oid, 'n'))
        for item in types:
            oid, typns, typname, typrelid, typarray, typowner = item[:6]
            typacl = item[6] if len(item) > 6 else None
            typtype = item[7] if len(item) > 7 else ('c' if typrelid else 'e')
            conn.execute('INSERT INTO pg_type VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                         (oid, typns, typname, typrelid, typarray, typowner,
                          json.dumps(typacl) if typacl is not None else None, typtype))
            conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)', ('pg_type', oid, 'n'))
            if typrelid:
                conn.execute('UPDATE pg_class SET reltype = ? WHERE oid = ? AND reltype = 0', (oid, typrelid))
        for item in default_acls:
            oid, defaclrole, defaclnamespace, defaclobjtype, defaclacl = item[:5]
            conn.execute('INSERT INTO pg_default_acl VALUES (?, ?, ?, ?, ?)',
                         (oid, defaclrole, defaclnamespace, defaclobjtype,
                          json.dumps(defaclacl) if defaclacl is not None else None))
        for item in init_privs:
            if len(item) >= 5:
                objoid, classoid, objsubid, privtype, privs = item[:5]
            else:
                objoid, classoid, objsubid, privs = item[:4]
                privtype = 'i'
            conn.execute(
                'INSERT INTO pg_init_privs VALUES (?, ?, ?, ?, ?)',
                (objoid, classoid.replace('pg_catalog.', ''), objsubid, privtype,
                 json.dumps(privs) if privs is not None else None),
            )
        for item in large_objects:
            oid, lomowner = item[:2]
            lomacl = item[2] if len(item) > 2 else None
            conn.execute('INSERT INTO pg_largeobject_metadata VALUES (?, ?, ?)',
                         (oid, lomowner, json.dumps(lomacl) if lomacl is not None else None))
        for item in depends:
            if len(item) >= 5:
                classid, objid, deptype, refclassid, refobjid = item[:5]
                conn.execute(
                    'INSERT INTO pg_depend (classid, objid, deptype, refclassid, refobjid) VALUES (?, ?, ?, ?, ?)',
                    (classid.replace('pg_catalog.', ''), objid, deptype,
                     refclassid.replace('pg_catalog.', '') if isinstance(refclassid, str) else refclassid,
                     refobjid),
                )
            else:
                classid, objid, deptype = item[:3]
                conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)',
                             (classid.replace('pg_catalog.', ''), objid, deptype))
        for item in deps:
            classid, objid, deptype, refclassid, refobjid = item[:5]
            conn.execute(
                'INSERT INTO pg_depend (classid, objid, deptype, refclassid, refobjid) VALUES (?, ?, ?, ?, ?)',
                (classid.replace('pg_catalog.', ''), objid, deptype,
                 refclassid.replace('pg_catalog.', '') if isinstance(refclassid, str) else refclassid,
                 refobjid),
            )
        fdw_rows = list(fdws)
        server_rows = []
        default_fdw_oid = 1
        for item in foreign_servers:
            oid, name, owner = item[:3]
            acl = item[3] if len(item) > 3 else None
            srvfdw = item[4] if len(item) > 4 else None
            server_rows.append((oid, name, owner, acl, srvfdw))
        if server_rows and not fdw_rows:
            fdw_rows.append((default_fdw_oid, 'dl_default_fdw', 'control', None))
            conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)',
                         ('pg_foreign_data_wrapper', default_fdw_oid, 'e'))
        control_fdws = [item[0] for item in fdw_rows if item[2] == 'control']
        fallback_fdw = control_fdws[0] if control_fdws else (fdw_rows[0][0] if fdw_rows else default_fdw_oid)
        for item in fdw_rows:
            oid, name, owner = item[:3]
            acl = item[3] if len(item) > 3 else None
            conn.execute('INSERT INTO pg_foreign_data_wrapper VALUES (?, ?, ?, ?)',
                         (oid, name, owner, json.dumps(acl) if acl is not None else None))
            conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)', ('pg_foreign_data_wrapper', oid, 'n'))
        fdw_owners = {item[0]: item[2] for item in fdw_rows}
        fdw_acls = {item[0]: (item[3] if len(item) > 3 else None) for item in fdw_rows}
        server_owners_by_fdw = {}
        srv_owners = {}
        srv_acls = {}
        for oid, name, owner, acl, srvfdw in server_rows:
            if srvfdw is None:
                srvfdw = fallback_fdw
            server_owners_by_fdw.setdefault(srvfdw, set()).add(owner)
            srv_owners[oid] = owner
            srv_acls[oid] = acl
            conn.execute('INSERT INTO pg_foreign_server VALUES (?, ?, ?, ?, ?)',
                         (oid, name, owner, json.dumps(acl) if acl is not None else None, srvfdw))
            conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)', ('pg_foreign_server', oid, 'n'))
        for ftrelid, ftserver in foreign_tables:
            conn.execute('INSERT INTO pg_foreign_table VALUES (?, ?)', (ftrelid, ftserver))
        for item in user_mappings:
            um_oid, umuser, umserver = item[:3]
            conn.execute('INSERT INTO pg_user_mapping VALUES (?, ?, ?)', (um_oid, umuser, umserver))
            conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)', ('pg_user_mapping', um_oid, 'n'))
        lang_rows = list(languages)
        if not any(item[0] == 14 for item in lang_rows):
            lang_rows.append((14, 'sql', 'postgres_super', None, 1))
        lang_map = {}
        for item in lang_rows:
            oid, name, owner = item[:3]
            acl = item[3] if len(item) > 3 else None
            trusted = 1 if (len(item) <= 4 or item[4]) else 0
            lang_map[oid] = (owner, acl, trusted)
            conn.execute('INSERT INTO pg_language VALUES (?, ?, ?, ?, ?)',
                         (oid, name, owner, json.dumps(acl) if acl is not None else None, trusted))
            conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)', ('pg_language', oid, 'n'))
        for tbl, rows in (('pg_ts_parser', ts_parsers), ('pg_ts_template', ts_templates)):
            for item in rows:
                conn.execute(f'INSERT INTO {tbl} VALUES (?, ?, ?)', item[:3])
                conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)', (tbl, item[0], 'n'))
        for item in access_methods:
            conn.execute('INSERT INTO pg_am VALUES (?, ?)', item[:2])
            conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)', ('pg_am', item[0], 'n'))
        for item in event_triggers:
            conn.execute('INSERT INTO pg_event_trigger VALUES (?, ?, ?)', item[:3])
            conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)', ('pg_event_trigger', item[0], 'n'))
        for item in publications:
            oid, pubname, pubowner = item[:3]
            puballtables = 1 if (len(item) > 3 and item[3]) else 0
            conn.execute('INSERT INTO pg_publication VALUES (?, ?, ?, ?)',
                         (oid, pubname, pubowner, puballtables))
            conn.execute('INSERT INTO pg_depend (classid, objid, deptype) VALUES (?, ?, ?)', ('pg_publication', oid, 'n'))
        for idx, item in enumerate(publication_namespaces, start=1):
            if len(item) >= 3:
                pn_oid, pnpubid, pnnspid = item[:3]
            else:
                pn_oid, (pnpubid, pnnspid) = 17000 + idx, item[:2]
            conn.execute('INSERT INTO pg_publication_namespace VALUES (?, ?, ?)',
                         (pn_oid, pnpubid, pnnspid))
        for idx, item in enumerate(publication_rels, start=1):
            if len(item) >= 3:
                pr_oid, prpubid, prrelid = item[:3]
            else:
                pr_oid, (prpubid, prrelid) = 18000 + idx, item[:2]
            conn.execute('INSERT INTO pg_publication_rel VALUES (?, ?, ?)',
                         (pr_oid, prpubid, prrelid))

        usage_edges = {}
        direct_edges = {}

        def _add_role_edge(subj, tgt, privs):
            if isinstance(privs, dict):
                direct_edges[(subj, tgt)] = dict(privs)
                if privs.get('USAGE'):
                    usage_edges.setdefault(subj, set()).add(tgt)
            elif privs:
                direct_edges[(subj, tgt)] = {'USAGE': True}
                usage_edges.setdefault(subj, set()).add(tgt)

        for key, privs in role_grants.items():
            if isinstance(key, tuple):
                _add_role_edge(key[0], key[1], privs)
            else:
                _add_role_edge('control', key, privs)
        for item in (role_memberships.items() if isinstance(role_memberships, dict) else role_memberships):
            if isinstance(role_memberships, dict):
                (subj, tgt), privs = item
            elif len(item) == 2:
                subj, tgt = item
                privs = {'USAGE': True}
            else:
                subj, tgt, privs = item[:3]
            _add_role_edge(subj, tgt, privs)

        def pg_has_role_3(subject, target, priv):
            if subject is None or target is None or priv is None:
                return None
            if int(server_version_num) < 160000 and priv == 'SET':
                raise RuntimeError('unrecognized privilege type: "SET"')
            if subject == target:
                return True
            if priv == 'USAGE':
                seen = {subject}
                stack = [subject]
                while stack:
                    cur = stack.pop()
                    for nxt in usage_edges.get(cur, ()):
                        if nxt == target:
                            return True
                        if nxt not in seen:
                            seen.add(nxt)
                            stack.append(nxt)
                return False
            return direct_edges.get((subject, target), {}).get(priv, False)

        def pg_has_role_2(target, priv):
            return pg_has_role_3('control', target, priv)

        def has_schema_privilege(role, nsp_oid, priv):
            if (role, nsp_oid, priv) in schema_create_revoked:
                return False
            owner = next((item[2] for item in schemas if item[0] == nsp_oid), None)
            if owner is not None and pg_has_role_3(role, owner, 'USAGE'):
                return True
            return (role, nsp_oid, priv) in schema_create

        def has_database_privilege(role, target_db, priv):
            return target_db in (db, db_oid) and priv == 'CREATE' and role in db_create_roles

        def has_foreign_data_wrapper_privilege(role, fdw_oid, priv):
            if priv != 'USAGE' or fdw_oid not in fdw_owners:
                return False
            if role == fdw_owners[fdw_oid]:
                return True
            if fdw_usage is not None:
                if (role, fdw_oid) in {(entry[0], entry[1]) for entry in fdw_usage}:
                    return True
            else:
                if role == 'control' or role in server_owners_by_fdw.get(fdw_oid, ()):
                    return True
            for entry in (fdw_acls.get(fdw_oid) or ()):
                if entry.get('grantee') in (role, 'PUBLIC'):
                    privs = entry.get('privs')
                    if privs is None or 'USAGE' in privs:
                        return True
            return False

        def has_server_privilege(role, srv_oid, priv):
            if priv != 'USAGE' or srv_oid not in srv_owners:
                return False
            if role == srv_owners[srv_oid]:
                return True
            if role == 'control' and role_grants.get(srv_owners[srv_oid], {}).get('USAGE', False):
                return True
            if server_usage is not None:
                if (role, srv_oid) in {(entry[0], entry[1]) for entry in server_usage}:
                    return True
            elif role == 'control':
                return True
            for entry in (srv_acls.get(srv_oid) or ()):
                if entry.get('grantee') in (role, 'PUBLIC'):
                    privs = entry.get('privs')
                    if privs is None or 'USAGE' in privs:
                        return True
            return False

        def has_language_privilege(role, lang_oid, priv):
            if priv != 'USAGE' or lang_oid not in lang_map:
                return False
            owner, acl, _trusted = lang_map[lang_oid]
            if language_usage is not None:
                return (role, lang_oid) in {(entry[0], entry[1]) for entry in language_usage}
            if acl is None:
                return True
            if role == owner or (role == 'control' and role_grants.get(owner, {}).get('USAGE', False)):
                return True
            for entry in acl:
                if entry.get('grantee') in (role, 'PUBLIC'):
                    privs = entry.get('privs')
                    if privs is None or 'USAGE' in privs:
                        return True
            return False

        conn.create_function('current_user', 0, lambda: 'control')
        conn.create_function('current_database', 0, lambda: db)
        conn.create_function('current_setting', 1, lambda name: server_version_num if name == 'server_version_num' else '')
        conn.create_function('pg_get_userbyid', 1, lambda role: 'unknown (OID=0)' if role == 0 else role)
        conn.create_function('has_database_privilege', 3, has_database_privilege)
        conn.create_function('has_foreign_data_wrapper_privilege', 3, has_foreign_data_wrapper_privilege)
        conn.create_function('has_server_privilege', 3, has_server_privilege)
        conn.create_function('has_language_privilege', 3, has_language_privilege)
        conn.create_function('pg_has_role', 2, pg_has_role_2)
        conn.create_function('pg_has_role', 3, pg_has_role_3)
        conn.create_function('has_schema_privilege', 3, has_schema_privilege)
        conn.create_function(
            'acldefault', 2,
            lambda objtype, owner: (
                None if (objtype is None or owner is None)
                else json.dumps({'acldefault': objtype, 'owner': owner})
            ),
        )

        restore_sql = pg.restore_sql_for_version(int(server_version_num))
        if int(server_version_num) < 150000:
            assert 'pg_publication_namespace' not in restore_sql
        assert sm.ACL_SQL in restore_sql
        assert sm.DEFAULT_ACL_SQL in restore_sql
        sql = restore_sql.split(',\n COALESCE((SELECT json_agg', 1)[0] + '\n FROM pg_catalog.pg_database d WHERE d.datname = current_database()'
        sql = sql.replace('pg_catalog.', '')
        sql = re.sub(r'::(?:regclass|oid|text)\b|::aclitem\[\]', '', sql)
        sql = re.sub(r'\bcurrent_user\b(?!\s*\()', 'current_user()', sql)
        sql = re.sub(r"([A-Za-z_][A-Za-z0-9_.]*)\s+!~\s+'\^pg_'", r"NOT (\1 LIKE 'pg\\_%' ESCAPE '\\')", sql)
        sql = re.sub(r"([A-Za-z_][A-Za-z0-9_.]*)\s+~\s+'\^pg_'", r"(\1 LIKE 'pg\\_%' ESCAPE '\\')", sql)
        sql = re.sub(
            r'aclexplode\(([^)]+)\)',
            r"(SELECT json_extract(value, '$.grantor') AS grantor FROM json_each(COALESCE(\1, '[]')))",
            sql,
        )
        row = conn.execute(sql).fetchone()
        acls = [
            {
                'schema': acl_r[0],
                'nspacl': _aclitem_list(json.loads(acl_r[1])) if acl_r[1] is not None else None,
                'relname': acl_r[2],
                'relacl': _aclitem_list(json.loads(acl_r[3])) if acl_r[3] is not None else None,
                'owner': acl_r[4],
                'kind': acl_r[5],
                'nspoid': acl_r[6],
                'reloid': acl_r[7] if acl_r[2] is not None else None,
                'nspowner': _DL103_OIDS['control'],
            }
            for acl_r in conn.execute(
                "SELECT n.nspname, n.nspacl, c.relname, c.relacl, c.relowner, c.relkind, n.oid, c.oid "
                "FROM pg_namespace n LEFT JOIN pg_class c ON c.relnamespace = n.oid "
                "WHERE NOT (n.nspname LIKE 'pg\\_%' ESCAPE '\\') AND n.nspname <> 'information_schema' "
                "ORDER BY n.nspname, c.relname"
            ).fetchall()
        ]
        default_acls_out = [
            {
                'role': da_r[0],
                'schema': da_r[1],
                'objtype': da_r[2],
                'acl': _aclitem_list(json.loads(da_r[3])) if da_r[3] is not None else None,
            }
            for da_r in conn.execute(
                "SELECT d.defaclrole, COALESCE(n.nspname, ''), d.defaclobjtype, d.defaclacl "
                "FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace "
                "ORDER BY 1, 2, 3"
            ).fetchall()
        ]
        return [dict(create_db=bool(row[0]), owners=bool(row[1]), acl=bool(row[2]),
                     no_large_objects=bool(row[3]), acls=acls, default_acls=default_acls_out)]
    finally:
        conn.close()


def _eval_sequences_sql(export_role, *, schemas, relations, seq_privileges=None, has_read_all_data=True):
    conn = sqlite3.connect(':memory:')
    priv_set = None if seq_privileges is None else set(seq_privileges)
    rel_map = {}
    try:
        conn.execute('CREATE TABLE pg_namespace (oid INTEGER, nspname TEXT, nspowner TEXT)')
        conn.execute('CREATE TABLE pg_class (oid INTEGER, relnamespace INTEGER, relname TEXT, relkind TEXT, relowner TEXT)')
        for item in schemas:
            conn.execute('INSERT INTO pg_namespace VALUES (?, ?, ?)', item[:3])
        for item in relations:
            oid, relns, relname, relkind, relowner = item[:5]
            relacl = item[5] if len(item) > 5 else None
            rel_map[oid] = (relowner, relacl)
            conn.execute('INSERT INTO pg_class VALUES (?, ?, ?, ?, ?)',
                         (oid, relns, relname, relkind, relowner))

        def has_seq_priv(role, oid, priv):
            if priv_set is not None:
                return (role, oid, priv) in priv_set
            owner, relacl = rel_map[oid]
            if role == owner:
                return True
            if priv == 'SELECT' and has_read_all_data:
                return True
            for entry in (relacl or ()):
                if entry.get('grantee') in (role, 'PUBLIC'):
                    privs = entry.get('privs')
                    if privs is None or priv in privs:
                        return True
            return False

        conn.create_function('current_user', 0, lambda: export_role)
        conn.create_function('has_sequence_privilege', 3, has_seq_priv)
        sql = pg.SEQUENCES.replace('pg_catalog.', '')
        sql = re.sub(r'\bcurrent_user\b(?!\s*\()', 'current_user()', sql)
        sql = re.sub(r"([A-Za-z_][A-Za-z0-9_.]*)\s+!~\s+'\^pg_'", r"NOT (\1 LIKE 'pg\\_%' ESCAPE '\\')", sql)
        return [dict(schema=row[0], name=row[1], usage=bool(row[2]), selectable=bool(row[3]))
                for row in conn.execute(sql).fetchall()]
    finally:
        conn.close()


class Exports(unittest.TestCase):
    def setUp(self):
        self.values = {'database.external_' + name + '_url': f'postgres://{user}:dummy@pg.invalid/{db}'
                       for name, user, db in
                       [('admin', 'control', 'postgres'), ('export', 'reader', 'postgres'),
                        ('mega2', 'app', 'a'), ('views', 'viewer', 'views')]}
        self.read = ReadOnly()

    def check(self, **kwargs):
        return pg.precheck(self.values, 'storage-only', self.read, **kwargs)

    def _run_restore_case(self, **restore_kwargs):
        ver = int(restore_kwargs.get('server_version_num', '160000'))
        expected_restore_sql = pg.restore_sql_for_version(ver)

        def sql_read(url, db, sql, params=()):
            if sql == pg.SERVER_VERSION:
                return [{'server_version_num': ver}]
            if sql == expected_restore_sql:
                return _eval_restore_sql(db, **restore_kwargs)
            return self.read(url, db, sql, params)

        return pg.precheck(self.values, 'storage-only', sql_read)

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
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_PREPARED_XACTS_PRESENT$'):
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
            if 'AS server_version_num' in sql:
                return json.dumps([{'server_version_num': 160000}])
            if 'pg_prepared_xacts' in sql:
                return json.dumps([])
            if 'has_database_privilege' in sql:
                return json.dumps([{'create_db': True, 'owners': True, 'acl': True, 'no_large_objects': True}])
            if 'has_sequence_privilege' in sql:
                return json.dumps([{'schema': 'public', 'name': 's1', 'usage': True, 'selectable': True}])
            if 'pg_catalog.pg_database' in sql:
                return json.dumps([
                    _dl85_db(name, direct=['control', 'reader', 'app', 'viewer'] if name != 'postgres' else [])
                    for name in ('a', 'views', 'postgres')
                ])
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
            if 'AS server_version_num' in sql:
                return json.dumps([{'server_version_num': 160000}])
            if 'pg_prepared_xacts' in sql:
                return json.dumps([])
            if 'has_database_privilege' in sql:
                return json.dumps([{'create_db': True, 'owners': True, 'acl': True, 'no_large_objects': True}])
            if 'has_sequence_privilege' in sql:
                return json.dumps([{'schema': 'public', 'name': 's1', 'usage': True, 'selectable': True}])
            if 'pg_catalog.pg_database' in sql:
                return json.dumps([
                    _dl85_db(name, direct=['control', 'reader', 'app', 'viewer'] if name != 'postgres' else [])
                    for name in ('a', 'views', 'postgres')
                ])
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
            if sql == pg.SERVER_VERSION:
                calls.append(('dl103_server_version', db))
                return self.read(url, db, sql, params)
            if sql == pg.RESTORE:
                calls.append(('dl103_restore', db))
                rows = self.read(url, db, sql, params)
                rows[0]['acls'] = [
                    _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': name,
                               'relacl': None, 'owner': 'control', 'kind': 'r',
                               'nspoid': 2200, 'reloid': 101 + idx})
                    for idx, name in enumerate(self.read.table_names)
                ]
                rows[0]['default_acls'] = []
                return rows
            if sql == pg.SEQUENCES:
                calls.append(('dl103_sequences', db))
                return self.read(url, db, sql, params)
            if sql == pg.PREPARED:
                calls.append(('dl103_prepared', db))
                return self.read(url, db, sql, params)
            raise AssertionError(sql)

        self.read.sequences = []
        snapshot = sm.external_preflight(self.values, 'storage-only', fake_read)
        self.assertEqual(snapshot['statements'], [
            'REVOKE CONNECT ON DATABASE "a" FROM PUBLIC, "app", "viewer"',
            'REVOKE CONNECT ON DATABASE "views" FROM PUBLIC, "app", "viewer"',
        ])
        first_dl103 = next(i for i, (kind, _) in enumerate(calls) if kind.startswith('dl103_'))
        last_role = max(i for i, (kind, _) in enumerate(calls)
                        if not kind.startswith('dl103_') and i < first_dl103)
        last_seq = max(i for i, (kind, _) in enumerate(calls) if kind == 'dl103_sequences')
        self.assertLess(last_role, first_dl103)
        self.assertEqual(
            calls[last_seq + 1:],
            [('dl103_restore', 'a'), ('dl103_restore', 'views'),
             ('member', 'postgres'), ('db', 'postgres'), ('dl103_prepared', 'postgres')],
        )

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
            if 'AS server_version_num' in sql:
                return '[{"server_version_num":160000}]\n'
            if 'pg_prepared_xacts' in sql:
                return '[]\n'
            if 'has_database_privilege' in sql:
                return '[{"create_db":true,"owners":true,"acl":true,"no_large_objects":true}]\n'
            if 'has_sequence_privilege' in sql:
                return '[{"schema":"public","name":"s1","usage":true,"selectable":true}]\n'
            if 'pg_catalog.pg_database' in sql:
                return json.dumps([
                    _dl85_db(name, direct=['control', 'reader', 'app', 'viewer'] if name != 'postgres' else [])
                    for name in ('a', 'views', 'postgres')
                ])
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
            def fail_oid_psql(url, db, sql, password=None, out=bad_payload):
                if 'AS server_version_num' in sql:
                    return '[{"server_version_num":160000}]\n'
                if 'pg_prepared_xacts' in sql:
                    return '[]\n'
                return out

            with patch.object(sm, 'psql', side_effect=fail_oid_psql):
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
                def fail_batch_psql(url, db, sql, password=None, out=bad):
                    if 'AS server_version_num' in sql:
                        return '[{"server_version_num":160000}]\n'
                    if 'pg_prepared_xacts' in sql:
                        return '[]\n'
                    return out

                with patch.object(sm, 'psql', side_effect=fail_batch_psql):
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
            if 'AS server_version_num' in sql:
                return json.dumps([{'server_version_num': 160000}])
            if 'pg_prepared_xacts' in sql:
                return json.dumps([])
            if 'has_database_privilege' in sql:
                return json.dumps([{'create_db': True, 'owners': True, 'acl': True, 'no_large_objects': True}])
            if 'has_sequence_privilege' in sql:
                return json.dumps([{'schema': 'public', 'name': 's1', 'usage': True, 'selectable': True}])
            if 'pg_catalog.pg_database' in sql:
                return json.dumps([
                    _dl85_db(name, direct=['control', 'reader', 'app', 'viewer'] if name != 'postgres' else [])
                    for name in ('a', 'views', 'postgres')
                ])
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
        self.assertIn(('a', 'LOCK', 'public', 'plain'), executed_ops)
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

        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_PREPARED_XACTS_PRESENT$'):
            pg.precheck(values, 'megaui', read, absent_dbs=['site'])
        self.assertEqual(bindings, [(['a', 'site', 'views'],)])
        self.assertEqual(probed, [])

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
        self.assertEqual(bindings, [(['a', 'site', 'views'],), (['a', 'site', 'views'],)])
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
            if 'AS server_version_num' in sql:
                return json.dumps([{'server_version_num': 160000}])
            if 'pg_prepared_xacts' in sql:
                return json.dumps([])
            if 'has_database_privilege' in sql and 'AS create_db' in sql:
                return json.dumps([{'create_db': True, 'owners': True, 'acl': True, 'no_large_objects': True,
                                    'acls': [_dl85_acl({'schema': 'public', 'nspacl': ['app=UC/control'],
                                                        'relname': 'first', 'relacl': ['app=r/control'], 'owner': 'control', 'kind': 'r'})],
                                    'default_acls': []}])
            if 'has_sequence_privilege' in sql:
                return json.dumps([])
            if 'pg_auth_members' in sql:
                return json.dumps([_dl85_member('control', p, admin=True, inherit=False) for p in ('app', 'viewer')])
            if 'pg_roles' in sql:
                return json.dumps([_dl85_role(r) for r in ('app', 'viewer', 'control', 'reader', 'migrate')])
            if 'pg_database' in sql:
                return json.dumps([_dl85_db(name, direct=['control', 'reader', 'migrate', 'app', 'viewer'] if name in ('a', 'views') else []) for name in ('a', 'views', 'postgres')])
            if 'nspacl' in sql and 'relacl' in sql:
                return json.dumps([_dl85_acl({'schema': 'public', 'nspacl': ['app=UC/control'],
                                              'relname': 'first', 'relacl': ['app=r/control'], 'owner': 'control', 'kind': 'r'})])
            if 'has_schema_privilege' in sql:
                return json.dumps([{'allowed': True}])
            if 'SELECT current_database()' in sql:
                return json.dumps([{'current_database': db}])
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
        restore_calls = [(url, db, sql) for url, db, sql in psql_calls if 'has_database_privilege' in sql and 'AS create_db' in sql]
        self.assertEqual([db for _, db, _ in restore_calls], ['a', 'views', 'a', 'views'])
        self.assertTrue(all('//control:' in url for url, _, _ in restore_calls))
        seq_calls = [(url, db, sql) for url, db, sql in psql_calls if 'has_sequence_privilege' in sql]
        self.assertEqual([db for _, db, _ in seq_calls], ['a', 'views', 'a', 'views'])
        self.assertTrue(all('//reader:' in url for url, _, _ in seq_calls))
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
                if sql == sm.DEFAULT_ACL_SQL:
                    return []
                if isinstance(sql, (list, tuple)):
                    probed_export.append(db)
                    if appear_at_export and db == 'a':
                        site_present[0] = True
                    schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                    tables = [dict(oid=101, nspoid=2200, schema='public', name='first', kind='r', populated=True,
                                   selectable=(db != 'site'), rls=False, force=False, bypass=False, owner=False)]
                    return [schemas, tables, schemas, tables]
                if sql == pg.SERVER_VERSION:
                    return [{'server_version_num': 160000}]
                if sql == pg.RESTORE:
                    probed_restore.append(db)
                    return [{'create_db': True, 'owners': True, 'acl': True, 'no_large_objects': True,
                             'acls': [_dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 'first',
                                                 'relacl': None, 'owner': 'control', 'kind': 'r'})],
                             'default_acls': []}]
                if sql == pg.SEQUENCES:
                    return []
                if sql == pg.PREPARED:
                    prepared_bindings.append(params)
                    return []
                raise AssertionError(sql)

            return read

        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            sm.external_preflight(values, 'megaui', make_read(True), absent_dbs=['site'])
        self.assertEqual(db_reads[0], 3)
        self.assertEqual(probed_export, ['a', 'views'])
        self.assertEqual(probed_restore, ['a', 'views', 'a', 'views'])
        self.assertEqual(prepared_bindings, [(['a', 'site', 'views'],)])

        # Direct pg.precheck call also catches site appearing during export batches.
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            pg.precheck(values, 'megaui', make_read(True), absent_dbs=['site'])

        # When site stays absent throughout the post-export DB inventory recheck,
        # preflight passes and still binds all managed dbs (including site) in 2PC check.
        snapshot = sm.external_preflight(values, 'megaui', make_read(False), absent_dbs=['site'])
        self.assertEqual(snapshot['absent_dbs'], ['site'])
        self.assertEqual(prepared_bindings, [(['a', 'site', 'views'],), (['a', 'site', 'views'],)])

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
                if 'AS server_version_num' in sql:
                    return json.dumps([{'server_version_num': 160000}])
                if 'pg_prepared_xacts' in sql:
                    return json.dumps([])
                if 'has_database_privilege' in sql and 'AS create_db' in sql:
                    db_acls = ([_dl85_acl(r) for r in acl_rows] if db == 'views' else
                               [_dl85_acl({'schema': 'public', 'nspacl': ['app=UC/control'],
                                           'relname': 'first', 'relacl': ['app=r/control'], 'owner': 'control'})])
                    return json.dumps([{'create_db': True, 'owners': True, 'acl': True, 'no_large_objects': True,
                                        'acls': db_acls, 'default_acls': []}])
                if 'has_sequence_privilege' in sql:
                    if db == 'views':
                        return json.dumps([
                            {'schema': row['schema'], 'name': row['relname'], 'usage': True, 'selectable': True}
                            for row in acl_rows if row.get('relname') and row.get('kind') == 'S'
                        ])
                    return json.dumps([])
                if 'pg_auth_members' in sql:
                    return json.dumps([_dl85_member('control', p, admin=True, inherit=False) for p in ('app', 'viewer')])
                if 'pg_roles' in sql:
                    return json.dumps([_dl85_role(r) for r in ('app', 'viewer', 'control', 'reader', 'migrate')])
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
                if sql == pg.SERVER_VERSION:
                    return [{'server_version_num': 160000}]
                if sql == pg.RESTORE:
                    return [{'create_db': True, 'owners': True, 'acl': True, 'no_large_objects': True}]
                if sql == pg.SEQUENCES:
                    return []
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
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_PREPARED_XACTS_PRESENT$'):
            run_catalog(prepared=[('a', 'tx_a')])

        megaui_vals = dict(self.values)
        for key, role, db in [('megaui', 'web', 'site'), ('migrator', 'migrate', 'site'),
                              ('db_init_admin', 'control', 'postgres')]:
            megaui_vals['database.external_' + key + '_url'] = f'postgres://{role}:dummy@pg.invalid/{db}'
        megaui_vals['database.external_prebuilt'] = False
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_PREPARED_XACTS_PRESENT$'):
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
            acl_rows = (
                copy.deepcopy(admin_acl_override)
                if admin_acl_override is not None
                else [_dl85_acl({
                    'schema': 'public', 'nspacl': None, 'relname': 'first',
                    'relacl': None, 'owner': 'control', 'kind': 'r',
                    'nspoid': 2200, 'reloid': 101,
                })]
            )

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
                    if db == 'a':
                        return copy.deepcopy(acl_rows)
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
                if sql == pg.SERVER_VERSION:
                    return [{'server_version_num': 160000}]
                if sql == pg.RESTORE:
                    db_acls = (
                        copy.deepcopy(acl_rows)
                        if db == 'a'
                        else [_dl85_acl({
                            'schema': 'public', 'nspacl': None, 'relname': 'first',
                            'relacl': None, 'owner': 'control', 'kind': 'r',
                            'nspoid': 2200, 'reloid': 101,
                        })]
                    )
                    return [{'create_db': True, 'owners': True, 'acl': True, 'no_large_objects': True,
                             'acls': db_acls, 'default_acls': []}]
                if sql == pg.SEQUENCES:
                    return []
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
        acl_rows = [_dl85_acl({
            'schema': 'public', 'nspacl': None, 'relname': 'first',
            'relacl': None, 'owner': 'control', 'kind': 'r',
            'nspoid': 2200, 'reloid': 101,
        })]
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
                    return acl_rows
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
                if sql == pg.SERVER_VERSION:
                    return [{'server_version_num': 160000}]
                if sql == pg.RESTORE:
                    return [{'create_db': True, 'owners': True, 'acl': True, 'no_large_objects': True,
                             'acls': acl_rows, 'default_acls': []}]
                if sql == pg.SEQUENCES:
                    return []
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

    def test_dl125_prepared_managed_vs_unrelated(self):
        self.read.prepared = ['B']
        self.check()
        for db in ('a', 'views'):
            self.read.prepared = ['B', db]
            with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_PREPARED_XACTS_PRESENT$'):
                self.check()

    def test_dl125_prepared_xact_before_lock_not_masked(self):
        self.read.prepared = ['a']
        self.read.bad = ('a', 'lock')
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_PREPARED_XACTS_PRESENT$'):
            self.check()
        self.assertEqual(self.read.calls, [('postgres', pg.PREPARED)])

    def test_dl125_trailing_prepared_xact_check_refuses(self):
        # Claude R67 P2-1: trailing pg_prepared_xacts read (:687) must act on pending rows
        # even when the leading pg_prepared_xacts read (:637) returned [].
        prepared_reads = [0]

        def late_prepared_read(url, db, sql, params=()):
            if sql == pg.PREPARED:
                prepared_reads[0] += 1
                if prepared_reads[0] == 1:
                    return []
                return [{'database': 'views', 'gid': 'late'}]
            return self.read(url, db, sql, params)

        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_PREPARED_XACTS_PRESENT$'):
            pg.precheck(self.values, 'storage-only', late_prepared_read)
        self.assertEqual(prepared_reads[0], 2)

    def test_dl125_malformed_prepared_xacts_reply_refuses_unprovable(self):
        # Claude R58 P2-5: non-list pg_prepared_xacts replies must refuse with
        # BACKUP_CONSISTENCY_UNPROVABLE rather than EXTERNAL_PG_PREPARED_XACTS_PRESENT.
        for bad_reply in ({}, None, '[]', ()):
            with self.subTest(direct_reply=bad_reply):
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    pg.check_pending(bad_reply)

            def bad_prepared_read(url, db, sql, params=(), _reply=bad_reply):
                if sql == pg.PREPARED:
                    return _reply
                return self.read(url, db, sql, params)

            with self.subTest(precheck_reply=bad_reply):
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    pg.precheck(self.values, 'storage-only', bad_prepared_read)

    def test_dl125_each_sequence_and_restore_grant(self):
        for key in ('sequence', 'usage', 'owners', 'acl', 'large_objects'):
            self.read.bad = ('views', key)
            with self.subTest(key=key), self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                self.check()

        self.read.bad = None

        bad_restore_rows = (
            ('restore_non_list', dict(create_db=True, owners=True, acl=True, no_large_objects=True)),
            ('restore_non_dict_row', ['bad']),
            ('restore_non_bool_owners', [dict(create_db=True, owners=1, acl=True, no_large_objects=True)]),
            ('restore_non_bool_acl', [dict(create_db=True, owners=True, acl=1, no_large_objects=True)]),
            ('restore_non_bool_no_lo', [dict(create_db=True, owners=True, acl=True, no_large_objects=1)]),
            ('restore_missing_key', [dict(create_db=True, owners=True, acl=True)]),
        )
        for label, bad_row in bad_restore_rows:
            def bad_restore(url, db, sql, params=(), out=bad_row):
                if sql == pg.RESTORE and db == 'views':
                    return out
                return self.read(url, db, sql, params)

            with self.subTest(label=label), \
                    self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                pg.precheck(self.values, 'storage-only', bad_restore)

        bad_seq_rows = (
            ('seq_non_list_dict', dict(usage=True, selectable=True)),
            ('seq_non_list_none', None),
            ('seq_non_list_str', 'bad'),
            ('seq_non_dict_row', ['bad']),
            ('seq_non_dict_none', [None]),
            ('seq_usage_int', [dict(schema='public', name='s1', usage=1, selectable=True)]),
            ('seq_selectable_int', [dict(schema='public', name='s1', usage=True, selectable=1)]),
            ('seq_missing_usage', [dict(schema='public', name='s1', selectable=True)]),
            ('seq_missing_selectable', [dict(schema='public', name='s1', usage=True)]),
            ('seq_missing_schema', [dict(name='s1', usage=True, selectable=True)]),
            ('seq_missing_name', [dict(schema='public', usage=True, selectable=True)]),
            ('seq_missing_schema_and_name', [dict(usage=True, selectable=True)]),
            ('seq_non_str_schema', [dict(schema=1, name='s1', usage=True, selectable=True)]),
            ('seq_empty_name', [dict(schema='public', name='', usage=True, selectable=True)]),
            ('seq_duplicate_ident', [
                dict(schema='public', name='s1', usage=True, selectable=True),
                dict(schema='public', name='s1', usage=True, selectable=True),
            ]),
        )
        for label, bad_seq in bad_seq_rows:
            sequences_read = []

            def bad_sequences(url, db, sql, params=(), out=bad_seq, seen=sequences_read):
                if sql == pg.SEQUENCES and db == 'views':
                    seen.append(db)
                    return out
                return self.read(url, db, sql, params)

            with self.subTest(label=label), \
                    self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                pg.precheck(self.values, 'storage-only', bad_sequences)
            self.assertEqual(sequences_read, ['views'])

    def test_dl125_sequences_sql_semantic_privileges_and_filters(self):
        # Claude P2-1: evaluate pg.SEQUENCES directly in SQLite to pin relkind = 'S',
        # system-schema filtering, per-column USAGE/SELECT mapping, and current_user vs relowner.
        schemas = [
            (11, 'pg_catalog', 'postgres'),
            (99, 'pg_temp_1', 'postgres'),
            (12000, 'information_schema', 'postgres'),
            (2200, 'public', 'control'),
        ]
        relations = [
            (10, 11, 'pg_seq', 'S', 'postgres'),
            (11, 99, 'temp_seq', 'S', 'postgres'),
            (12, 12000, 'info_seq', 'S', 'postgres'),
            (101, 2200, 't', 'r', 'app'),
            (102, 2200, 't_idx', 'i', 'app'),
            (201, 2200, 's1', 'S', 'app'),
        ]

        def run_seq(privs):
            def seq_read(url, db, sql, params=()):
                if sql == pg.SEQUENCES:
                    return _eval_sequences_sql('reader', schemas=schemas, relations=relations,
                                               seq_privileges=privs)
                return self.read(url, db, sql, params)

            return pg.precheck(self.values, 'storage-only', seq_read)

        # Positive: reader has USAGE + SELECT on managed 'S' sequence; 'r', 'i', and system 'S' have none.
        run_seq({('reader', 201, 'USAGE'), ('reader', 201, 'SELECT')})

        # Missing USAGE (even when SELECT is granted to reader and owner 'app' has both) refuses.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_seq({('reader', 201, 'SELECT'), ('app', 201, 'USAGE'), ('app', 201, 'SELECT')})

        # Missing SELECT (even when USAGE is granted to reader and owner 'app' has both) refuses.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_seq({('reader', 201, 'USAGE'), ('app', 201, 'USAGE'), ('app', 201, 'SELECT')})

    def test_dl125_restore_sql_empty_schema_set_false_and_owner_schema_create(self):
        # Codex P1 repro: GRANT schema_owner TO control WITH INHERIT TRUE, SET FALSE on empty schema.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'schema_owner': {'USAGE': True, 'SET': False}},
                schemas=[(2200, 'public', 'control'), (2201, 'extra', 'schema_owner')],
                relations=[(101, 2200, 't', 'r', 'control')],
                db_create=('control', 'schema_owner'),
            )

        # Positive AC5 + Claude P2-2 / R20 P2-2.3: empty schema_owner with SET TRUE + superuser-owned
        # system schemas/objects (across pg_catalog and information_schema, including internal-language
        # routines, domains, and non-NULL ACLs) filtered out passes preflight without needing database
        # CREATE on schema_owner.
        self._run_restore_case(
            role_grants={'schema_owner': {'USAGE': True, 'SET': True},
                         'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=[
                (11, 'pg_catalog', 'postgres_super', [{'grantor': 'postgres_super'}]),
                (12000, 'information_schema', 'postgres_super', [{'grantor': 'postgres_super'}]),
                (2200, 'public', 'control'),
                (2201, 'extra', 'schema_owner'),
            ],
            relations=[
                (10, 11, 'pg_class', 'r', 'postgres_super', [{'grantor': 'postgres_super'}]),
                (11, 12000, 'tables', 'v', 'postgres_super', [{'grantor': 'postgres_super'}]),
                (101, 2200, 't', 'r', 'control'),
            ],
            columns=[(10, 'relname', 1, False, [{'grantor': 'postgres_super'}])],
            languages=[(12, 'internal', 'postgres_super', None, False)],
            routines=[
                (201, 11, 'pg_version', 'postgres_super', [{'grantor': 'postgres_super'}], 12),
                (202, 12000, '_pg_truetypid', 'postgres_super', [{'grantor': 'postgres_super'}], 14),
            ],
            types=[
                (23, 11, 'int4', 0, 0, 'postgres_super', [{'grantor': 'postgres_super'}], 'b'),
                (12010, 12000, 'sql_identifier', 0, 0, 'postgres_super', [{'grantor': 'postgres_super'}], 'd'),
            ],
            default_acls=[(12020, 'postgres_super', 11, 'r', [{'grantor': 'postgres_super'}]),
                          (12021, 'postgres_super', 12000, 'r', [{'grantor': 'postgres_super'}])],
            statistics_ext=[(12030, 11, 'pg_stx', 'postgres_super')],
            collations=[(12031, 11, 'pg_c', 'postgres_super'), (12032, 12000, 'info_c', 'postgres_super')],
            conversions=[(12033, 11, 'pg_conv', 'postgres_super')],
            operators=[(12034, 11, 'pg_eq', 'postgres_super')],
            opclasses=[(12035, 11, 'pg_opc', 'postgres_super')],
            opfamilies=[(12036, 11, 'pg_opf', 'postgres_super')],
            ts_configs=[(12037, 11, 'pg_cfg', 'postgres_super')],
            ts_dicts=[(12038, 11, 'pg_dct', 'postgres_super')],
            ts_parsers=[(12039, 11, 'pg_prs')],
            ts_templates=[(12040, 11, 'pg_tmpl')],
            init_privs=[
                (11, 'pg_namespace', 0, 'i', [{'grantor': 'postgres_super'}]),
                (10, 'pg_class', 0, 'i', [{'grantor': 'postgres_super'}]),
                (10, 'pg_class', 1, 'i', [{'grantor': 'postgres_super'}]),
                (201, 'pg_proc', 0, 'i', [{'grantor': 'postgres_super'}]),
                (23, 'pg_type', 0, 'i', [{'grantor': 'postgres_super'}]),
            ],
        )

        # Claude R20 P2-2.2: non-NULL datacl requires USAGE membership on db_owner (even with SET).
        row_dbo_acl = _eval_restore_sql(
            'a',
            db_owner='dbo',
            role_grants={'dbo': {'SET': True, 'USAGE': False}},
            schemas=[(2200, 'public', 'control')],
            relations=[(101, 2200, 't', 'r', 'control')],
            db_acl=[{'grantor': 'dbo'}],
        )[0]
        self.assertTrue(row_dbo_acl['owners'])
        self.assertFalse(row_dbo_acl['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                db_owner='dbo',
                role_grants={'dbo': {'SET': True, 'USAGE': False}},
                schemas=[(2200, 'public', 'control')],
                relations=[(101, 2200, 't', 'r', 'control')],
                db_acl=[{'grantor': 'dbo'}],
            )

        # Negative AC5 case: control identity losing database CREATE fails.
        row = _eval_restore_sql(
            'a',
            role_grants={'schema_owner': {'USAGE': True, 'SET': True}},
            schemas=[(2200, 'public', 'control'), (2201, 'extra', 'schema_owner')],
            relations=[(101, 2200, 't', 'r', 'control')],
            db_create=(),
        )[0]
        self.assertFalse(row['create_db'])
        self.assertTrue(row['owners'])
        self.assertTrue(row['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'schema_owner': {'USAGE': True, 'SET': True}},
                schemas=[(2200, 'public', 'control'), (2201, 'extra', 'schema_owner')],
                relations=[(101, 2200, 't', 'r', 'control')],
                db_create=(),
            )

        # Database owner and PG15+ default public owner pg_database_owner do not need explicit database CREATE.
        self._run_restore_case(
            db_owner='db_owner',
            role_grants={'db_owner': {'USAGE': True, 'SET': True}},
            schemas=[(2200, 'public', 'control'), (2201, 'extra', 'db_owner')],
            relations=[(101, 2200, 't', 'r', 'control')],
            db_create=('control',),
        )
        self._run_restore_case(
            role_grants={'pg_database_owner': {'USAGE': True, 'SET': True}},
            schemas=[(2200, 'public', 'pg_database_owner')],
            relations=[(101, 2200, 't', 'r', 'control')],
            schema_create={('control', 2200, 'CREATE')},
            db_create=('control',),
        )

        # Negative clause: datdba lacking SET.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                db_owner='db_owner',
                role_grants={'db_owner': {'USAGE': True, 'SET': False}},
                schemas=[(2200, 'public', 'control')],
                relations=[(101, 2200, 't', 'r', 'control')],
            )

        # Negative clause: relation owner lacking SET.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'rel_owner': {'USAGE': True, 'SET': False}},
                schemas=[(2200, 'public', 'control'), (2201, 'extra', 'control')],
                relations=[(102, 2201, 't2', 'r', 'rel_owner')],
                schema_create={('rel_owner', 2201, 'CREATE')},
            )

        # Target relation owner with SET TRUE still fails if lacking CREATE in schema.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'rel_owner': {'USAGE': False, 'SET': True}},
                schemas=[(2200, 'public', 'control'), (2201, 'extra', 'control')],
                relations=[(102, 2201, 't2', 'r', 'rel_owner')],
            )

        # Non-extension r/p/m/S relations require inherited USAGE in addition to SET (Codex R56 P1 / Claude R56 P2-1):
        # SET=True with USAGE=False must refuse owners even with NULL relacl and schema CREATE; USAGE=True passes.
        row_set_only_rel = _eval_restore_sql(
            'a',
            role_grants={'rel_owner': {'USAGE': False, 'SET': True}},
            schemas=[(2200, 'public', 'control'), (2201, 'extra', 'control')],
            relations=[(102, 2201, 't2', 'r', 'rel_owner')],
            schema_create={('rel_owner', 2201, 'CREATE')},
        )[0]
        self.assertFalse(row_set_only_rel['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'rel_owner': {'USAGE': False, 'SET': True}},
                schemas=[(2200, 'public', 'control'), (2201, 'extra', 'control')],
                relations=[(102, 2201, 't2', 'r', 'rel_owner')],
                schema_create={('rel_owner', 2201, 'CREATE')},
            )
        # Codex R64 P1-1: source-only GRANT CREATE ON SCHEMA extra TO rel_owner (where rel_owner
        # neither owns extra nor inherits n.nspowner with USAGE) must be REFUSED because pg_dump
        # emits schema ACLs after ALTER ... OWNER TO.
        source_only_custom = _eval_restore_sql(
            'a',
            role_grants={'rel_owner': {'USAGE': True, 'SET': True}},
            schemas=[(2200, 'public', 'control'), (2201, 'extra', 'control')],
            relations=[(102, 2201, 't2', 'r', 'rel_owner')],
            schema_create={('rel_owner', 2201, 'CREATE')},
        )[0]
        self.assertFalse(source_only_custom['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'rel_owner': {'USAGE': True, 'SET': True}},
                schemas=[(2200, 'public', 'control'), (2201, 'extra', 'control')],
                relations=[(102, 2201, 't2', 'r', 'rel_owner')],
                schema_create={('rel_owner', 2201, 'CREATE')},
            )

        # (a) Replay-time authority on custom schema extra passes when rel_owner inherits n.nspowner
        # (USAGE) or when rel_owner itself owns extra (with current_user inheriting n.nspowner).
        self._run_restore_case(
            role_grants={'rel_owner': {'USAGE': True, 'SET': True}},
            role_memberships={('rel_owner', 'control'): {'USAGE': True}},
            schemas=[(2200, 'public', 'control'), (2201, 'extra', 'control')],
            relations=[(102, 2201, 't2', 'r', 'rel_owner')],
        )
        self._run_restore_case(
            role_grants={'rel_owner': {'USAGE': True, 'SET': True}},
            schemas=[(2200, 'public', 'control'), (2201, 'extra', 'rel_owner')],
            relations=[(102, 2201, 't2', 'r', 'rel_owner')],
        )

        # (b) Pre-existing public schema with granted CREATE still passes without rel_owner -> nspowner USAGE.
        self._run_restore_case(
            role_grants={'rel_owner': {'USAGE': True, 'SET': True}},
            schemas=[(2200, 'public', 'control')],
            relations=[(101, 2200, 't', 'r', 'rel_owner')],
            schema_create={('rel_owner', 2200, 'CREATE')},
        )

        # Claude P1-1: INHERIT FALSE, SET TRUE with NULL/default ACL passes both owners and acl;
        # once the same owner's schema/relation carries a non-NULL ACL, acl fails closed (USAGE=False).
        row_null_acl = _eval_restore_sql(
            'a',
            role_grants={'schema_owner': {'USAGE': False, 'SET': True}},
            schemas=[(2200, 'public', 'control'), (2201, 'extra', 'schema_owner')],
            relations=[(101, 2200, 't', 'r', 'control')],
            db_create=('control', 'schema_owner'),
        )[0]
        self.assertTrue(row_null_acl['owners'])
        self.assertTrue(row_null_acl['acl'])
        self._run_restore_case(
            role_grants={'schema_owner': {'USAGE': False, 'SET': True}},
            schemas=[(2200, 'public', 'control'), (2201, 'extra', 'schema_owner')],
            relations=[(101, 2200, 't', 'r', 'control')],
            db_create=('control', 'schema_owner'),
        )

        row_custom_acl = _eval_restore_sql(
            'a',
            role_grants={'schema_owner': {'USAGE': False, 'SET': True}},
            schemas=[(2200, 'public', 'control'), (2201, 'extra', 'schema_owner', [{'grantor': 'schema_owner'}])],
            relations=[(101, 2200, 't', 'r', 'control')],
            db_create=('control', 'schema_owner'),
        )[0]
        self.assertTrue(row_custom_acl['owners'])
        self.assertFalse(row_custom_acl['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'schema_owner': {'USAGE': False, 'SET': True}},
                schemas=[(2200, 'public', 'control'), (2201, 'extra', 'schema_owner', [{'grantor': 'schema_owner'}])],
                relations=[(101, 2200, 't', 'r', 'control')],
                db_create=('control', 'schema_owner'),
            )

    def test_dl125_managed_role_owned_objects_default_vs_custom_acls(self):
        # Claude P1-1: role_precheck requires admin -> managed (app/viewer) to have admin=True, inherit=False.
        # Under PostgreSQL BIGSERIAL/OWNED BY semantics, managed-role-owned sequences ALWAYS refuse:
        #   - NULL relacl: exporter lacks USAGE (pg_read_all_data only grants SELECT, not USAGE).
        #   - GRANT USAGE, SELECT TO reader: grantor is the managed owner, which fails RESTORE.acl
        #     because admin -> managed has INHERIT FALSE (USAGE=False).
        # Existing databases must instead have tables, sequences, and routines owned by a non-managed
        # role (e.g. mega2_migrator 'migrate') held by admin with SET+USAGE (or MEMBER+USAGE on PG<16),
        # with USAGE, SELECT granted on sequences to the export role.
        self.values['database.external_mega2_migrator_url'] = 'postgres://migrate:dummy@pg.invalid/a'

        def run_topology(*, seq_owner_by_db, seq_relacl=None, relacl=None, attacl=None, proacl=None,
                         migrate_usage=True, managed_inherit=False, server_version_num='160000',
                         restore_trace=None):
            def full_read(url, db, sql, params=()):
                if isinstance(sql, (list, tuple)):
                    schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                    tables = [dict(oid=101, nspoid=2200, schema='public', name='t', kind='r', populated=True,
                                   selectable=True, rls=False, force=False, bypass=False, owner=False)]
                    return [schemas, tables, schemas, tables]
                if sql == sm.ROLE_SQL:
                    return [_dl85_role(r) for r in ('app', 'viewer', 'control', 'reader', 'migrate')]
                if sql == sm.MEMBER_SQL:
                    members = [_dl85_member('control', p, admin=True, inherit=managed_inherit) for p in ('app', 'viewer')]
                    members.append(_dl85_member('control', 'migrate', admin=False, inherit=migrate_usage, set_option=True))
                    return members
                if sql == sm.DB_SQL:
                    return [_dl85_db(name, direct=['control', 'reader', 'migrate', 'app', 'viewer']
                                     if name in ('a', 'views') else [])
                            for name in ('a', 'views', 'postgres')]
                if sql == sm.ACL_SQL:
                    owner = seq_owner_by_db[db]
                    return [
                        _dl85_acl({'schema': 'public', 'nspacl': ['app=UC/control', 'viewer=UC/control'],
                                   'relname': 't', 'relacl': _aclitem_list(relacl), 'owner': owner, 'kind': 'r',
                                   'nspoid': 2200, 'reloid': 101}),
                        _dl85_acl({'schema': 'public', 'nspacl': ['app=UC/control', 'viewer=UC/control'],
                                   'relname': 't_id_seq', 'relacl': _aclitem_list(seq_relacl), 'owner': owner, 'kind': 'S',
                                   'nspoid': 2200, 'reloid': 102}),
                    ]
                if sql == sm.CREATE_SQL:
                    return [{'allowed': True}]
                if sql == sm.DEFAULT_ACL_SQL:
                    return []
                if sql == pg.SEQUENCES:
                    owner = seq_owner_by_db[db]
                    return _eval_sequences_sql(
                        'reader',
                        schemas=[(2200, 'public', 'control')],
                        relations=[
                            (101, 2200, 't', 'r', owner, relacl),
                            (102, 2200, 't_id_seq', 'S', owner, seq_relacl),
                        ],
                    )
                if sql == pg.SERVER_VERSION:
                    return [{'server_version_num': int(server_version_num)}]
                if sql == pg.restore_sql_for_version(int(server_version_num)):
                    owner = seq_owner_by_db[db]
                    mig_grants = ({'USAGE': migrate_usage, 'SET': True}
                                  if int(server_version_num) >= 160000
                                  else {'USAGE': migrate_usage, 'MEMBER': True})
                    res = _eval_restore_sql(
                        db,
                        server_version_num=server_version_num,
                        role_grants={
                            'app': {'USAGE': managed_inherit, 'SET': True, 'MEMBER': True},
                            'viewer': {'USAGE': managed_inherit, 'SET': True, 'MEMBER': True},
                            'migrate': mig_grants,
                            'broker': {'USAGE': True, 'SET': True, 'MEMBER': True},
                        },
                        schemas=[(2200, 'public', 'control', [
                            {'grantee': 'app', 'grantor': 'control', 'privs': ('USAGE', 'CREATE')},
                            {'grantee': 'viewer', 'grantor': 'control', 'privs': ('USAGE', 'CREATE')},
                        ])],
                        relations=[
                            (101, 2200, 't', 'r', owner, relacl),
                            (102, 2200, 't_id_seq', 'S', owner, seq_relacl),
                        ],
                        columns=([(101, 'c1', 1, False, attacl)] if attacl is not None else ()),
                        routines=[(201, 2200, 'app_fn', owner, proacl)],
                        schema_create={(owner, 2200, 'CREATE')},
                    )
                    if restore_trace is not None:
                        restore_trace.append((db, res[0]))
                    return res
                return self.read(url, db, sql, params)

            return sm.external_preflight(self.values, 'storage-only', full_read)

        # Case A: managed-owned sequence with NULL ACL refuses (exporter lacks USAGE).
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_topology(seq_owner_by_db={'a': 'app', 'views': 'viewer'}, seq_relacl=None)

        # Case B: managed-owned sequence with GRANT USAGE, SELECT TO reader refuses (RESTORE.acl=False).
        case_b_restore = []
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_topology(
                seq_owner_by_db={'a': 'app', 'views': 'viewer'},
                seq_relacl=[{'grantee': 'reader', 'grantor': 'app', 'privs': ('USAGE', 'SELECT')}],
                restore_trace=case_b_restore,
            )
        self.assertTrue(case_b_restore)
        self.assertFalse(case_b_restore[-1][1]['acl'])

        # Case C: on PG16+, per-grant SET+USAGE allows non-managed migrator ownership alongside
        # non-inherited admin -> managed grants.
        snapshot = run_topology(
            seq_owner_by_db={'a': 'migrate', 'views': 'migrate'},
            seq_relacl=[{'grantee': 'reader', 'grantor': 'migrate', 'privs': ('USAGE', 'SELECT')}],
            managed_inherit=False,
            migrate_usage=True,
            server_version_num='160000',
        )
        self.assertEqual(snapshot['managed_roles'], ['app', 'viewer'])

        # Case C-PG15 refusals: PG15 applies INHERIT uniformly across direct memberships of control.
        # - control NOINHERIT: migrate_usage=False fails both RESTORE.owners (r/S require USAGE) and sequence relacl.
        # - control INHERIT: migrate_usage=True, but managed_inherit=True fails role_precheck.
        for managed_inherit, migrate_usage, expected_code in (
            (False, False, 'BACKUP_CONSISTENCY_UNPROVABLE'),
            (True, True, 'EXTERNAL_PG_ADMIN_INHERIT_FORBIDDEN'),
        ):
            with self.subTest(pg15_refusal=(managed_inherit, migrate_usage)), \
                    self.assertRaisesRegex(sm.Refusal, f'^{expected_code}$'):
                run_topology(
                    seq_owner_by_db={'a': 'migrate', 'views': 'migrate'},
                    seq_relacl=[{'grantee': 'reader', 'grantor': 'migrate', 'privs': ('USAGE', 'SELECT')}],
                    managed_inherit=managed_inherit,
                    migrate_usage=migrate_usage,
                    server_version_num='150000',
                )

        # Case C-PG15 realizable pass: control (NOINHERIT) owns objects directly and grants USAGE, SELECT
        # on sequences to the dedicated export role.
        pg15_snapshot = run_topology(
            seq_owner_by_db={'a': 'control', 'views': 'control'},
            seq_relacl=[{'grantee': 'reader', 'grantor': 'control', 'privs': ('USAGE', 'SELECT')}],
            managed_inherit=False,
            migrate_usage=False,
            server_version_num='150000',
        )
        self.assertEqual(pg15_snapshot['managed_roles'], ['app', 'viewer'])

        # Negative checks on Case C: missing USAGE on sequence, missing admin USAGE on migrate, or delegated grantor.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_topology(
                seq_owner_by_db={'a': 'migrate', 'views': 'migrate'},
                seq_relacl=[{'grantee': 'reader', 'grantor': 'migrate', 'privs': ('SELECT',)}],
            )
        for bad_kwargs in (
            dict(migrate_usage=False),
            dict(relacl=[{'grantor': 'broker'}]),
            dict(attacl=[{'grantor': 'broker'}]),
            dict(proacl=[{'grantor': 'broker'}]),
        ):
            with self.subTest(bad=bad_kwargs), \
                    self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                run_topology(
                    seq_owner_by_db={'a': 'migrate', 'views': 'migrate'},
                    seq_relacl=[{'grantee': 'reader', 'grantor': 'migrate', 'privs': ('USAGE', 'SELECT')}],
                    **bad_kwargs,
                )

    def test_dl125_stock_external_install_migrate_and_rerun_with_nologin_owner(self):
        # Claude P1-1: stock external deployment (no mega2-migrator service) uses a NOLOGIN
        # owner role `mega2_owner` on PG16+ with DB-scoped `ALTER ROLE app IN DATABASE a SET role = mega2_owner`
        # and `ALTER DEFAULT PRIVILEGES FOR ROLE mega2_owner IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO reader`,
        # so both Install 1 (empty DB) and Install 2 (after mega2 migrates as app -> mega2_owner) pass
        # both `_role_precheck` and `pg_precheck.precheck` end-to-end.
        values = {
            'database.mode': 'external',
            'database.external_admin_url': 'postgres://control:dummy@pg.invalid/postgres',
            'database.external_export_url': 'postgres://reader:dummy@pg.invalid/postgres',
            'database.external_mega2_url': 'postgres://app:dummy@pg.invalid/a',
        }
        plan = sm.external_plan(values, 'storage-only')
        env = sm.external_env(plan, values)
        self.assertIn('mega2', env)
        self.assertNotIn('mega2-migrator', env)

        def run_stock_lifecycle(*, migrated, control_owner_inherit=True,
                                include_default_seq_privs=True, managed_inherit=False):
            seq_relacl = (
                [{'grantee': 'reader', 'grantor': 'mega2_owner', 'privs': ('USAGE', 'SELECT')}]
                if (migrated and include_default_seq_privs) else None
            )
            default_seq_acl = ['reader=Ur/mega2_owner'] if include_default_seq_privs else []
            default_acls_eval = (
                [(16501, 'mega2_owner', 2200, 'S',
                  [{'grantee': 'reader', 'grantor': 'mega2_owner', 'privs': ('USAGE', 'SELECT')}])]
                if include_default_seq_privs else ()
            )
            schema_acl = [
                {'grantee': 'app', 'grantor': 'control', 'privs': ('USAGE', 'CREATE')},
                {'grantee': 'mega2_owner', 'grantor': 'control', 'privs': ('USAGE', 'CREATE')},
            ]
            schema_acl_str = ['app=UC/control', 'mega2_owner=UC/control']
            relations = (
                [
                    (101, 2200, 't', 'r', 'mega2_owner', None),
                    (102, 2200, 't_id_seq', 'S', 'mega2_owner', seq_relacl),
                ]
                if migrated else []
            )

            def full_read(url, db, sql, params=()):
                if isinstance(sql, (list, tuple)):
                    schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                    tables = (
                        [dict(oid=101, nspoid=2200, schema='public', name='t', kind='r', populated=True,
                              selectable=True, rls=False, force=False, bypass=False, owner=False)]
                        if migrated else []
                    )
                    return [schemas, tables, schemas, tables]
                if sql == sm.ROLE_SQL:
                    return [
                        _dl85_role('app'),
                        _dl85_role('control', create_role=True, signal=True),
                        _dl85_role('reader'),
                        _dl85_role('mega2_owner', login=False),
                        _dl85_role('postgres_super', superuser=True),
                    ]
                if sql == sm.MEMBER_SQL:
                    return [
                        _dl85_member('control', 'app', admin=True, inherit=managed_inherit, set_option=True),
                        _dl85_member('control', 'mega2_owner', admin=False,
                                     inherit=control_owner_inherit, set_option=True),
                        _dl85_member('app', 'mega2_owner', admin=False, inherit=True, set_option=True),
                    ]
                if sql == sm.DB_SQL:
                    return [
                        _dl85_db(
                            'a', direct=['control', 'reader', 'app'],
                            settings=[{'role': _DL103_OIDS['app'], 'config': ['role=mega2_owner']}],
                        ),
                        _dl85_db('B', owner='postgres_super', direct=['postgres_super'], public_connect=True),
                        _dl85_db('postgres', owner='postgres_super', direct=[]),
                    ]
                if sql == sm.ACL_SQL:
                    if not migrated:
                        return [_dl85_acl({
                            'schema': 'public', 'nspacl': schema_acl_str,
                            'relname': None, 'relacl': None, 'owner': None, 'kind': None,
                            'nspoid': 2200, 'reloid': None,
                        })]
                    return [
                        _dl85_acl({'schema': 'public', 'nspacl': schema_acl_str, 'relname': 't',
                                   'relacl': None, 'owner': 'mega2_owner', 'kind': 'r',
                                   'nspoid': 2200, 'reloid': 101}),
                        _dl85_acl({'schema': 'public', 'nspacl': schema_acl_str, 'relname': 't_id_seq',
                                   'relacl': _aclitem_list(seq_relacl), 'owner': 'mega2_owner', 'kind': 'S',
                                   'nspoid': 2200, 'reloid': 102}),
                    ]
                if sql == sm.CREATE_SQL:
                    return [{'allowed': True}]
                if sql == sm.DEFAULT_ACL_SQL:
                    return (
                        [{'role': 'mega2_owner', 'schema': 'public', 'objtype': 'S', 'acl': default_seq_acl}]
                        if include_default_seq_privs else []
                    )
                if sql == pg.SEQUENCES:
                    return _eval_sequences_sql(
                        'reader',
                        schemas=[(2200, 'public', 'control')],
                        relations=relations,
                        has_read_all_data=False,
                    )
                if sql == pg.SERVER_VERSION:
                    return [{'server_version_num': 160000}]
                if sql == pg.restore_sql_for_version(160000):
                    return _eval_restore_sql(
                        db,
                        server_version_num='160000',
                        role_grants={
                            'app': {'USAGE': managed_inherit, 'SET': True, 'MEMBER': True},
                            'mega2_owner': {'USAGE': control_owner_inherit, 'SET': True, 'MEMBER': True},
                            ('app', 'mega2_owner'): {'USAGE': True, 'SET': True, 'MEMBER': True},
                        },
                        schemas=[(2200, 'public', 'control', schema_acl)],
                        relations=relations,
                        default_acls=default_acls_eval,
                        schema_create={('mega2_owner', 2200, 'CREATE')},
                    )
                if sql == pg.PREPARED:
                    return []
                raise AssertionError(sql)

            snap = sm.external_preflight(values, 'storage-only', full_read)
            pg.precheck(values, 'storage-only', full_read)
            return snap

        # 1) Install 1 on empty database `a` passes.
        snap1 = run_stock_lifecycle(migrated=False)
        self.assertEqual(snap1['managed_roles'], ['app'])
        self.assertEqual(snap1['external_pg_lock_state']['orig_managed_db_settings']['a'],
                         [{'role': _DL103_OIDS['app'], 'config': ['role=mega2_owner']}])

        # 2 & 3) Stock mega2 migrates as `app` (effective role `mega2_owner`) creating table `t` +
        # sequence `t_id_seq` with default USAGE, SELECT granted to `reader`; Install 2 re-run passes.
        snap2 = run_stock_lifecycle(migrated=True)
        self.assertEqual(snap2['managed_roles'], ['app'])
        self.assertEqual(snap2['statements'], ['REVOKE CONNECT ON DATABASE "a" FROM PUBLIC, "app"'])

        # Negative guards: missing default sequence privilege or missing control->mega2_owner USAGE
        # refuses Install 2; enabling inherit on control->app refuses Install 1.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_stock_lifecycle(migrated=True, include_default_seq_privs=False)
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_stock_lifecycle(migrated=True, control_owner_inherit=False)
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_ADMIN_INHERIT_FORBIDDEN$'):
            run_stock_lifecycle(migrated=False, managed_inherit=True)

    def test_dl125_standalone_types_enum_and_domain_owners_and_acls(self):
        # Codex P1-1: standalone pg_type enums/domains (typrelid=0, excluding array companions)
        # must check typowner SET/MEMBER + schema CREATE + non-NULL typacl USAGE/grantors.
        schemas = [(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'control')]
        relations = [(101, 2200, 't', 'r', 'control')]
        enum_and_array = [
            (301, 2200, 'dl125_state', 0, 302, 'dl125_enum_owner', None),
            (302, 2200, '_dl125_state', 0, 0, 'dl125_enum_owner', None),
            (303, 2200, 't', 101, 0, 'dl125_enum_owner', None),
        ]

        for ver, grants in (
            ('160000', {'dl125_enum_owner': {'USAGE': False, 'SET': False}}),
            ('150000', {'dl125_enum_owner': {'USAGE': False, 'MEMBER': False}}),
        ):
            with self.subTest(ver=ver, reason='no_set_or_member'):
                row = _eval_restore_sql(
                    'a', server_version_num=ver, role_grants=grants, schemas=schemas,
                    relations=relations, types=enum_and_array,
                    schema_create={('dl125_enum_owner', 2200, 'CREATE')},
                )[0]
                self.assertFalse(row['owners'])
                self.assertTrue(row['acl'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        server_version_num=ver, role_grants=grants, schemas=schemas,
                        relations=relations, types=enum_and_array,
                        schema_create={('dl125_enum_owner', 2200, 'CREATE')},
                    )

        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'dl125_enum_owner': {'USAGE': True, 'SET': True}},
                schemas=schemas, relations=relations, types=enum_and_array,
            )

        # Claude R16 P2-3: standalone pg_type requires current_user schema USAGE even with SET + CREATE
        # (tested on pre-existing public schema owned by pub_owner so advance grants isolate schema USAGE/CREATE).
        pub_schemas = [(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'pub_owner')]
        pub_type = [(304, 2200, 'pub_enum', 0, 0, 'dl125_enum_owner', None)]
        no_cur_usage_row = _eval_restore_sql(
            'a',
            role_grants={'pub_owner': {'SET': True, 'USAGE': False},
                         'dl125_enum_owner': {'SET': True, 'USAGE': False}},
            schemas=pub_schemas,
            relations=[],
            types=pub_type,
            schema_create={('control', 2200, 'CREATE'), ('dl125_enum_owner', 2200, 'CREATE')},
        )[0]
        self.assertFalse(no_cur_usage_row['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'pub_owner': {'SET': True, 'USAGE': False},
                             'dl125_enum_owner': {'SET': True, 'USAGE': False}},
                schemas=pub_schemas,
                relations=[],
                types=pub_type,
                schema_create={('control', 2200, 'CREATE'), ('dl125_enum_owner', 2200, 'CREATE')},
            )
        self._run_restore_case(
            role_grants={'pub_owner': {'SET': True, 'USAGE': False},
                         'dl125_enum_owner': {'SET': True, 'USAGE': False}},
            schemas=pub_schemas,
            relations=[],
            types=pub_type,
            schema_create={('control', 2200, 'USAGE'), ('control', 2200, 'CREATE'),
                           ('dl125_enum_owner', 2200, 'CREATE')},
        )

        # Claude R20 P2-2.1: standalone pg_type also requires current_user schema CREATE even with USAGE.
        no_cur_create_row = _eval_restore_sql(
            'a',
            role_grants={'pub_owner': {'SET': True, 'USAGE': False},
                         'dl125_enum_owner': {'SET': True, 'USAGE': False}},
            schemas=pub_schemas,
            relations=[],
            types=pub_type,
            schema_create={('control', 2200, 'USAGE'), ('dl125_enum_owner', 2200, 'CREATE')},
        )[0]
        self.assertFalse(no_cur_create_row['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'pub_owner': {'SET': True, 'USAGE': False},
                             'dl125_enum_owner': {'SET': True, 'USAGE': False}},
                schemas=pub_schemas,
                relations=[],
                types=pub_type,
                schema_create={('control', 2200, 'USAGE'), ('dl125_enum_owner', 2200, 'CREATE')},
            )

        for grants, typacl in (
            ({'dl125_enum_owner': {'USAGE': False, 'SET': True}}, [{'grantor': 'dl125_enum_owner'}]),
            ({'dl125_enum_owner': {'USAGE': True, 'SET': True}, 'broker': {'USAGE': True, 'SET': True}},
             [{'grantor': 'broker'}]),
        ):
            with self.subTest(typacl=typacl):
                types_acl = [
                    (301, 2200, 'dl125_state', 0, 302, 'dl125_enum_owner', typacl),
                    (302, 2200, '_dl125_state', 0, 0, 'dl125_enum_owner', None),
                ]
                row = _eval_restore_sql(
                    'a', role_grants=grants, schemas=schemas, relations=relations,
                    types=types_acl, schema_create={('dl125_enum_owner', 2200, 'CREATE')},
                )[0]
                self.assertTrue(row['owners'])
                self.assertFalse(row['acl'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        role_grants=grants, schemas=schemas, relations=relations,
                        types=types_acl, schema_create={('dl125_enum_owner', 2200, 'CREATE')},
                    )

        self._run_restore_case(
            role_grants={'dl125_enum_owner': {'USAGE': True, 'SET': True}},
            schemas=schemas,
            relations=relations,
            types=[
                (10, 11, 'int4', 0, 0, 'postgres_super', None),
                (301, 2200, 'dl125_state', 0, 302, 'dl125_enum_owner', [{'grantor': 'dl125_enum_owner'}]),
                (302, 2200, '_dl125_state', 0, 0, 'array_companion_ungranted', None),
                (303, 2200, 't', 101, 0, 'rowtype_ungranted', [{'grantor': 'broker'}]),
                (304, 2200, 'dl125_domain', 0, 0, 'dl125_enum_owner', None),
            ],
            schema_create={('dl125_enum_owner', 2200, 'CREATE')},
        )

    def test_dl125_composite_type_typacl_and_rowtype_exclusions(self):
        # Codex P1: CREATE TYPE ... AS (...) creates a backing pg_class row with relkind='c' and
        # nonzero pg_type.typrelid; typacl must still check owner USAGE and reject delegated grantors
        # while keeping ordinary relation rowtypes (relkind in r/p/v/m/f) and array companions excluded.
        self.assertIn("rc.relkind = 'c'", pg.RESTORE)

        # Positive: control-owned composite type with owner-only typacl passes cleanly.
        self._run_restore_case(
            role_grants={},
            schemas=[(2200, 'public', 'control')],
            relations=[(101, 2200, 'pair', 'c', 'control', None)],
            types=[
                (301, 2200, 'pair', 101, 302, 'control', [{'grantor': 'control'}]),
                (302, 2200, '_pair', 0, 0, 'array_companion_ungranted', [{'grantor': 'broker'}]),
            ],
        )

        # Positive: non-control composite owner with USAGE+SET+CREATE, plus ordinary relation rowtypes
        # (relkind in r/p/v/m/f) remaining excluded from pg_type owner & typacl checks.
        rowtype_rels = [
            (101 + idx, 2200, f'rel_{kind}', kind, 'control', None)
            for idx, kind in enumerate(('r', 'p', 'v', 'm', 'f'))
        ]
        rowtype_types = [
            (401 + idx, 2200, f'rel_{kind}', 101 + idx, 0, 'rowtype_ungranted', [{'grantor': 'broker'}])
            for idx, kind in enumerate(('r', 'p', 'v', 'm', 'f'))
        ]
        self._run_restore_case(
            role_grants={'comp_owner': {'USAGE': True, 'SET': True}},
            schemas=[(2200, 'public', 'control')],
            relations=rowtype_rels + [(120, 2200, 'pair', 'c', 'comp_owner', None)],
            types=rowtype_types + [
                (301, 2200, 'pair', 120, 302, 'comp_owner', [{'grantor': 'comp_owner'}]),
                (302, 2200, '_pair', 0, 0, 'array_companion_ungranted', [{'grantor': 'broker'}]),
            ],
            foreign_servers=[(16430, 'srv1', 'control', None)],
            foreign_tables=[(105, 16430)],
            schema_create={('comp_owner', 2200, 'CREATE')},
        )

        # Negative: delegated grantor on composite type typacl refuses BACKUP_CONSISTENCY_UNPROVABLE.
        delegated_case = dict(
            role_grants={},
            schemas=[(2200, 'public', 'control')],
            relations=[(101, 2200, 'pair', 'c', 'control', None)],
            types=[
                (301, 2200, 'pair', 101, 302, 'control', [{'grantor': 'control'}, {'grantor': 'broker'}]),
                (302, 2200, '_pair', 0, 0, 'control', None),
            ],
        )
        row = _eval_restore_sql('a', **delegated_case)[0]
        self.assertTrue(row['owners'])
        self.assertFalse(row['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(**delegated_case)

        # Negative: non-control composite owner lacking USAGE with non-NULL typacl refuses acl.
        no_usage_case = dict(
            role_grants={'comp_owner': {'USAGE': False, 'SET': True}},
            schemas=[(2200, 'public', 'control')],
            relations=[(101, 2200, 'pair', 'c', 'comp_owner', None)],
            types=[
                (301, 2200, 'pair', 101, 302, 'comp_owner', [{'grantor': 'comp_owner'}]),
                (302, 2200, '_pair', 0, 0, 'comp_owner', None),
            ],
            schema_create={('comp_owner', 2200, 'CREATE')},
        )
        row_no_usage = _eval_restore_sql('a', **no_usage_case)[0]
        self.assertTrue(row_no_usage['owners'])
        self.assertFalse(row_no_usage['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(**no_usage_case)

        # Negative: composite owner lacking SET fails owners via backing relkind='c' relation.
        no_set_case = dict(
            role_grants={'comp_owner': {'USAGE': True, 'SET': False}},
            schemas=[(2200, 'public', 'control')],
            relations=[(101, 2200, 'pair', 'c', 'comp_owner', None)],
            types=[(301, 2200, 'pair', 101, 302, 'comp_owner', None)],
            schema_create={('comp_owner', 2200, 'CREATE')},
        )
        row_no_set = _eval_restore_sql('a', **no_set_case)[0]
        self.assertFalse(row_no_set['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(**no_set_case)

    def test_dl125_large_objects_refused(self):
        # Codex P1-2: PostgreSQL large objects (pg_largeobject_metadata) are unsupported and refused.
        schemas = [(2200, 'public', 'control')]
        relations = [(101, 2200, 't', 'r', 'control')]
        for lo_rows in (
            [(812500, 'dl125_lo_owner', [{'grantee': 'reader', 'grantor': 'dl125_lo_owner'}])],
            [(812500, 'dl125_lo_owner', None)],
            [(812501, 'control', None)],
        ):
            with self.subTest(lo_rows=lo_rows):
                row = _eval_restore_sql(
                    'a', role_grants={'dl125_lo_owner': {'USAGE': True, 'SET': True}},
                    schemas=schemas, relations=relations, large_objects=lo_rows,
                )[0]
                self.assertTrue(row['create_db'])
                self.assertTrue(row['owners'])
                self.assertTrue(row['acl'])
                self.assertFalse(row['no_large_objects'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        role_grants={'dl125_lo_owner': {'USAGE': True, 'SET': True}},
                        schemas=schemas, relations=relations, large_objects=lo_rows,
                    )

        self._run_restore_case(role_grants={}, schemas=schemas, relations=relations, large_objects=())

    def test_dl125_extension_member_objects_excluded_in_owners(self):
        # Claude P2-2: pg_trgm extension member objects (deptype='e') owned by bootstrap superuser
        # with unmodified NULL ACLs must pass owners, while non-extension superuser objects or
        # extension members with custom non-NULL ACLs still refuse.
        schemas = [(2200, 'public', 'control'), (2201, 'mega2_extensions', 'control')]
        relations = [(101, 2200, 't', 'r', 'control'), (102, 2201, 'ext_tbl', 'r', 'postgres_super')]
        routines = [(201, 2201, 'similarity', 'postgres_super', None)]
        types = [(301, 2201, 'gtrgm', 0, 0, 'postgres_super', None)]
        ext_deps = [
            ('pg_class', 102, 'e'),
            ('pg_proc', 201, 'e'),
            ('pg_type', 301, 'e'),
        ]

        self._run_restore_case(
            role_grants={'postgres_super': {'USAGE': False, 'SET': False}},
            schemas=schemas, relations=relations, routines=routines, types=types, depends=ext_deps,
        )

        row_no_dep = _eval_restore_sql(
            'a', role_grants={'postgres_super': {'USAGE': False, 'SET': False}},
            schemas=schemas, relations=[(101, 2200, 't', 'r', 'control')], routines=routines,
        )[0]
        self.assertFalse(row_no_dep['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'postgres_super': {'USAGE': False, 'SET': False}},
                schemas=schemas, relations=[(101, 2200, 't', 'r', 'control')], routines=routines,
            )

        row_ext_acl = _eval_restore_sql(
            'a', role_grants={'postgres_super': {'USAGE': False, 'SET': False}},
            schemas=schemas, relations=[(101, 2200, 't', 'r', 'control')],
            routines=[(201, 2201, 'similarity', 'postgres_super', [{'grantor': 'postgres_super'}])],
            depends=[('pg_proc', 201, 'e')],
        )[0]
        self.assertTrue(row_ext_acl['owners'])
        self.assertFalse(row_ext_acl['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'postgres_super': {'USAGE': False, 'SET': False}},
                schemas=schemas, relations=[(101, 2200, 't', 'r', 'control')],
                routines=[(201, 2201, 'similarity', 'postgres_super', [{'grantor': 'postgres_super'}])],
                depends=[('pg_proc', 201, 'e')],
            )

    def test_dl125_routine_owners_and_acls(self):
        # Codex P1-1: standalone pg_proc routine owners & schema CREATE, plus proacl restore checks.
        schemas = [
            (11, 'pg_catalog', 'postgres_super'),
            (2200, 'public', 'control'),
            (2201, 'extra', 'control'),
        ]
        relations = [(101, 2200, 't', 'r', 'control')]
        routines = [
            (10, 11, 'pg_builtin', 'postgres_super'),
            (201, 2200, 'dl125_f', 'dl125_fn'),
        ]

        # Negative: dl125_fn owns no relation, has CREATE on public, but control has no SET/MEMBER on dl125_fn.
        for ver, grants in (
            ('160000', {'dl125_fn': {'USAGE': False, 'SET': False}}),
            ('150000', {'dl125_fn': {'USAGE': False, 'MEMBER': False}}),
        ):
            with self.subTest(ver=ver, reason='no_set_or_member'):
                row = _eval_restore_sql(
                    'a',
                    server_version_num=ver,
                    role_grants=grants,
                    schemas=schemas,
                    relations=relations,
                    routines=routines,
                    schema_create={('dl125_fn', 2200, 'CREATE')},
                )[0]
                self.assertTrue(row['create_db'])
                self.assertFalse(row['owners'])
                self.assertTrue(row['acl'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        server_version_num=ver,
                        role_grants=grants,
                        schemas=schemas,
                        relations=relations,
                        routines=routines,
                        schema_create={('dl125_fn', 2200, 'CREATE')},
                    )

        # Negative: dl125_fn has SET/MEMBER, but lacks CREATE on containing schema public.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'dl125_fn': {'USAGE': False, 'SET': True}},
                schemas=schemas,
                relations=relations,
                routines=routines,
            )

        # Positive: dl125_fn has SET/MEMBER + CREATE on public and default (NULL) proacl.
        for ver, grants in (
            ('160000', {'dl125_fn': {'USAGE': False, 'SET': True}}),
            ('150000', {'dl125_fn': {'USAGE': False, 'MEMBER': True}}),
        ):
            with self.subTest(ver=ver, reason='positive_default_proacl'):
                self._run_restore_case(
                    server_version_num=ver,
                    role_grants=grants,
                    schemas=schemas,
                    relations=relations,
                    routines=routines,
                    schema_create={('dl125_fn', 2200, 'CREATE')},
                )

        # Negative: non-NULL proacl with USAGE=False or delegated grantor refuses.
        for grants, proacl in (
            ({'dl125_fn': {'USAGE': False, 'SET': True}}, [{'grantor': 'dl125_fn'}]),
            ({'dl125_fn': {'USAGE': True, 'SET': True}, 'broker': {'USAGE': True, 'SET': True}},
             [{'grantor': 'broker'}]),
        ):
            with self.subTest(proacl=proacl):
                row = _eval_restore_sql(
                    'a',
                    role_grants=grants,
                    schemas=schemas,
                    relations=relations,
                    routines=[(201, 2200, 'dl125_f', 'dl125_fn', proacl)],
                    schema_create={('dl125_fn', 2200, 'CREATE')},
                )[0]
                self.assertTrue(row['owners'])
                self.assertFalse(row['acl'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        role_grants=grants,
                        schemas=schemas,
                        relations=relations,
                        routines=[(201, 2200, 'dl125_f', 'dl125_fn', proacl)],
                        schema_create={('dl125_fn', 2200, 'CREATE')},
                    )

        # Positive: non-NULL proacl with USAGE=True and non-delegated grantor passes.
        self._run_restore_case(
            role_grants={'dl125_fn': {'USAGE': True, 'SET': True}},
            schemas=schemas,
            relations=relations,
            routines=[(201, 2200, 'dl125_f', 'dl125_fn', [{'grantor': 'dl125_fn'}, {'grantor': 'control'}])],
            schema_create={('dl125_fn', 2200, 'CREATE')},
        )

    def test_dl125_default_acls_global_and_schema(self):
        # Codex P1-2: pg_default_acl entries (schema-scoped and database-wide) require USAGE on
        # defaclrole, schema USAGE when defaclnamespace <> 0, and non-delegated grantors.
        schemas = [
            (11, 'pg_catalog', 'postgres_super'),
            (2200, 'public', 'control'),
            (2201, 'extra', 'other_owner'),
        ]
        relations = [(101, 2200, 't', 'r', 'control')]

        # Negative: schema-scoped and database-wide default ACLs when control lacks USAGE on dl125_defaults.
        for label, nsp_oid in (('schema_scoped', 2200), ('database_wide', 0)):
            with self.subTest(label=label):
                row = _eval_restore_sql(
                    'a',
                    role_grants={
                        'other_owner': {'USAGE': True, 'SET': True},
                        'dl125_defaults': {'USAGE': False, 'SET': True},
                    },
                    schemas=schemas,
                    relations=relations,
                    default_acls=[(301, 'dl125_defaults', nsp_oid, 'r', [{'grantor': 'dl125_defaults'}])],
                )[0]
                self.assertTrue(row['owners'])
                self.assertFalse(row['acl'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        role_grants={
                            'other_owner': {'USAGE': True, 'SET': True},
                            'dl125_defaults': {'USAGE': False, 'SET': True},
                        },
                        schemas=schemas,
                        relations=relations,
                        default_acls=[(301, 'dl125_defaults', nsp_oid, 'r', [{'grantor': 'dl125_defaults'}])],
                    )

        # Negative: schema-scoped default ACL where control lacks USAGE on target schema 2201.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'other_owner': {'USAGE': False, 'SET': True}},
                schemas=schemas,
                relations=relations,
                default_acls=[(302, 'control', 2201, 'r', [{'grantor': 'control'}])],
            )

        # Negative: delegated grantor in pg_default_acl and dangling defaclnamespace both refuse.
        for bad_da in (
            [(303, 'control', 2200, 'r', [{'grantor': 'broker'}])],
            [(304, 'control', 9999, 'r', [{'grantor': 'control'}])],
        ):
            with self.subTest(bad_da=bad_da), \
                    self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                self._run_restore_case(
                    role_grants={'other_owner': {'USAGE': True, 'SET': True}, 'broker': {'USAGE': True, 'SET': True}},
                    schemas=schemas,
                    relations=relations,
                    default_acls=bad_da,
                )

        # Positive: database-wide (0) and schema-scoped (2201) default ACLs pass when control holds
        # USAGE on defaclrole + target schema and no delegated grantor is present; system schema ignored.
        self._run_restore_case(
            role_grants={
                'other_owner': {'USAGE': True, 'SET': True},
                'dl125_defaults': {'USAGE': True, 'SET': True},
            },
            schemas=schemas,
            relations=relations,
            schema_create={('control', 2201, 'USAGE')},
            default_acls=[
                (300, 'postgres_super', 11, 'r', [{'grantor': 'postgres_super'}]),
                (301, 'dl125_defaults', 0, 'r', [{'grantor': 'dl125_defaults'}]),
                (302, 'dl125_defaults', 2201, 'r', [{'grantor': 'dl125_defaults'}, {'grantor': 'control'}]),
            ],
        )

    def test_dl125_pg15_vs_pg16_restore_compatibility(self):
        # PG 15 (server_version_num=150000): uses MEMBER and never calls pg_has_role(..., 'SET').
        # Non-extension r/p/m/S relations still require USAGE=True even when MEMBER=True; MEMBER=True, USAGE=False refuses.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                server_version_num='150000',
                db_owner='db_owner',
                role_grants={
                    'db_owner': {'USAGE': True, 'MEMBER': True},
                    'schema_owner': {'USAGE': True, 'MEMBER': True},
                    'rel_owner': {'USAGE': False, 'MEMBER': True},
                },
                role_memberships={('rel_owner', 'schema_owner'): {'USAGE': True}},
                schemas=[(2200, 'public', 'control'), (2201, 'extra', 'schema_owner')],
                relations=[(102, 2201, 't2', 'r', 'rel_owner')],
                schema_create={('rel_owner', 2201, 'CREATE')},
                db_create=('control', 'schema_owner'),
            )
        self._run_restore_case(
            server_version_num='150000',
            db_owner='db_owner',
            role_grants={
                'db_owner': {'USAGE': True, 'MEMBER': True},
                'schema_owner': {'USAGE': True, 'MEMBER': True},
                'rel_owner': {'USAGE': True, 'MEMBER': True},
            },
            role_memberships={('rel_owner', 'schema_owner'): {'USAGE': True}},
            schemas=[(2200, 'public', 'control'), (2201, 'extra', 'schema_owner')],
            relations=[(102, 2201, 't2', 'r', 'rel_owner')],
            schema_create={('rel_owner', 2201, 'CREATE')},
            db_create=('control', 'schema_owner'),
        )
        for bad_role in ('db_owner', 'schema_owner', 'rel_owner'):
            grants = {
                'db_owner': {'USAGE': True, 'MEMBER': True},
                'schema_owner': {'USAGE': True, 'MEMBER': True},
                'rel_owner': {'USAGE': True, 'MEMBER': True},
            }
            grants[bad_role] = {'USAGE': True, 'MEMBER': False}
            with self.subTest(pg15_bad_member=bad_role), \
                    self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                self._run_restore_case(
                    server_version_num='150000',
                    db_owner='db_owner',
                    role_grants=grants,
                    role_memberships={('rel_owner', 'schema_owner'): {'USAGE': True}},
                    schemas=[(2200, 'public', 'control'), (2201, 'extra', 'schema_owner')],
                    relations=[(102, 2201, 't2', 'r', 'rel_owner')],
                    schema_create={('rel_owner', 2201, 'CREATE')},
                    db_create=('control', 'schema_owner'),
                )

        # PG 16+ (server_version_num=160000): requires SET; MEMBER=True with SET=False refuses.
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                server_version_num='160000',
                role_grants={'rel_owner': {'USAGE': True, 'MEMBER': True, 'SET': False}},
                role_memberships={('rel_owner', 'control'): {'USAGE': True}},
                schemas=[(2200, 'public', 'control'), (2201, 'extra', 'control')],
                relations=[(102, 2201, 't2', 'r', 'rel_owner')],
                schema_create={('rel_owner', 2201, 'CREATE')},
            )
        self._run_restore_case(
            server_version_num='160000',
            role_grants={'rel_owner': {'USAGE': True, 'MEMBER': False, 'SET': True}},
            role_memberships={('rel_owner', 'control'): {'USAGE': True}},
            schemas=[(2200, 'public', 'control'), (2201, 'extra', 'control')],
            relations=[(102, 2201, 't2', 'r', 'rel_owner')],
            schema_create={('rel_owner', 2201, 'CREATE')},
        )

    def test_dl125_delegated_acl_grantors_across_datacl_nspacl_relacl(self):
        scenarios = (
            ('datacl', dict(
                db_acl=[{'grantor': 'broker'}],
                schemas=[(2200, 'public', 'control'), (2201, 'data', 'control')],
                relations=[(101, 2201, 't', 'r', 'control')],
            )),
            ('nspacl', dict(
                db_acl=None,
                schemas=[(2200, 'public', 'control'), (2201, 'data', 'control', [{'grantor': 'broker'}])],
                relations=[],
            )),
            ('relacl', dict(
                db_acl=None,
                schemas=[(2200, 'public', 'control'), (2201, 'data', 'control')],
                relations=[(101, 2201, 't', 'r', 'control', [{'grantor': 'broker'}])],
            )),
        )
        for acl_kind, cfg in scenarios:
            for ver in ('160000', '150000'):
                for grants in ({},
                               {'broker': {'USAGE': True, 'SET': True, 'MEMBER': True}},
                               {'broker': {'USAGE': False, 'SET': False, 'MEMBER': False}}):
                    with self.subTest(acl_kind=acl_kind, ver=ver, grants=grants):
                        row = _eval_restore_sql(
                            'a',
                            server_version_num=ver,
                            role_grants=grants,
                            **cfg,
                        )[0]
                        self.assertTrue(row['create_db'])
                        self.assertTrue(row['owners'])
                        self.assertFalse(row['acl'])
                        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                            self._run_restore_case(server_version_num=ver, role_grants=grants, **cfg)

        self._run_restore_case(
            server_version_num='160000',
            db_owner='db_owner',
            db_acl=[{'grantor': 'control'}, {'grantor': 'db_owner'}],
            role_grants={
                'db_owner': {'USAGE': True, 'SET': True},
                'schema_owner': {'USAGE': True, 'SET': True},
                'rel_owner': {'USAGE': True, 'SET': True},
            },
            role_memberships={('rel_owner', 'schema_owner'): {'USAGE': True}},
            schemas=[(2200, 'public', 'control'), (2201, 'data', 'schema_owner', [{'grantor': 'schema_owner'}])],
            relations=[(101, 2201, 't', 'r', 'rel_owner', [{'grantor': 'rel_owner'}, {'grantor': 'control'}])],
            schema_create={('rel_owner', 2201, 'CREATE')},
            db_create=('control', 'schema_owner'),
        )

    def test_dl125_column_acl_grantors_refused(self):
        self.assertIn('pg_catalog.pg_attribute', pg.RESTORE)
        self.assertIn('aclexplode(col.attacl)', pg.RESTORE)
        self.assertIn('col.attnum > 0', pg.RESTORE)
        self.assertIn('NOT col.attisdropped', pg.RESTORE)
        self.assertIn('col.attacl IS NOT NULL', pg.RESTORE)

        schemas = [(2200, 'public', 'control'), (2201, 'data', 'control')]
        relations = [(101, 2201, 't', 'r', 'rel_owner')]
        owner_grants = {'rel_owner': {'USAGE': True, 'SET': True}}
        owner_memberships = {('rel_owner', 'control'): {'USAGE': True}}
        schema_create = {('rel_owner', 2201, 'CREATE')}

        for extra in ({}, {'broker': {'USAGE': True, 'SET': True}}):
            with self.subTest(broker_grants=extra):
                grants = dict(owner_grants, **extra)
                columns = [(101, 'id', 1, False, [{'grantor': 'broker'}])]
                row = _eval_restore_sql('a', role_grants=grants, role_memberships=owner_memberships,
                                        schemas=schemas, relations=relations, columns=columns,
                                        schema_create=schema_create)[0]
                self.assertTrue(row['create_db'])
                self.assertTrue(row['owners'])
                self.assertFalse(row['acl'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(role_grants=grants, role_memberships=owner_memberships,
                                           schemas=schemas, relations=relations, columns=columns,
                                           schema_create=schema_create)

        # Column ACL with USAGE=False on rel_owner (even when relacl is NULL) must refuse acl
        # (and on relkind='r' also refuses owners; on relkind='v' owners passes while acl refuses).
        row_no_usage = _eval_restore_sql(
            'a',
            role_grants={'rel_owner': {'USAGE': False, 'SET': True}},
            role_memberships=owner_memberships,
            schemas=schemas,
            relations=relations,
            columns=[(101, 'id', 1, False, [{'grantor': 'rel_owner'}])],
            schema_create=schema_create,
        )[0]
        self.assertFalse(row_no_usage['owners'])
        self.assertFalse(row_no_usage['acl'])
        row_view_col_no_usage = _eval_restore_sql(
            'a',
            role_grants={'rel_owner': {'USAGE': False, 'SET': True}},
            role_memberships=owner_memberships,
            schemas=schemas,
            relations=[(101, 2201, 'v_col', 'v', 'rel_owner')],
            columns=[(101, 'id', 1, False, [{'grantor': 'rel_owner'}])],
            schema_create=schema_create,
        )[0]
        self.assertTrue(row_view_col_no_usage['owners'])
        self.assertFalse(row_view_col_no_usage['acl'])

        for grantor in ('control', 'rel_owner'):
            with self.subTest(grantor=grantor):
                columns = [(101, 'id', 1, False, [{'grantor': grantor}])]
                row = _eval_restore_sql('a', role_grants=owner_grants, role_memberships=owner_memberships,
                                        schemas=schemas, relations=relations, columns=columns,
                                        schema_create=schema_create)[0]
                self.assertTrue(row['acl'])
                self._run_restore_case(role_grants=owner_grants, role_memberships=owner_memberships,
                                       schemas=schemas, relations=relations, columns=columns,
                                       schema_create=schema_create)

        system_schemas = schemas + [(11, 'pg_catalog', 'control')]
        system_relations = relations + [(102, 11, 't2', 'r', 'rel_owner')]
        sys_col_acl = [{'grantor': 'broker'}]
        for label, cols, sch, rels, extra_init_privs, expected_acl in (
            ('system_column', [(101, 'ctid', -1, False, sys_col_acl)], schemas, relations, (), True),
            ('dropped_column', [(101, 'old', 2, True, sys_col_acl)], schemas, relations, (), True),
            ('null_attacl', [(101, 'id', 1, False, None)], schemas, relations, (), True),
            ('system_schema_unchanged_init_privs', [(102, 'id', 1, False, sys_col_acl)],
             system_schemas, system_relations, [(102, 'pg_class', 1, 'i', sys_col_acl)], True),
            ('system_schema_modified_acl', [(102, 'id', 1, False, sys_col_acl)],
             system_schemas, system_relations, (), False),
        ):
            with self.subTest(label=label):
                row = _eval_restore_sql('a', role_grants=owner_grants, role_memberships=owner_memberships,
                                        schemas=sch, relations=rels, columns=cols,
                                        schema_create=schema_create, init_privs=extra_init_privs)[0]
                self.assertIs(row['acl'], expected_acl)

    def test_dl125_cli_preflight_failure_has_zero_project_writes(self):
        from tempfile import TemporaryDirectory
        values = dict(self.values, **{'deployment.mode': 'storage-only', 'database.mode': 'external',
                      'deployment.project_name': 'demo', 'deployment.non_interactive': True,
                      'deployment.dry_run': False})
        self.read.prepared = ['views']
        admin_url = sm.external_plan(values, 'storage-only')['urls']['admin']
        instances = sm._db_catalog(self.read(admin_url, 'postgres', sm.DB_SQL))
        members = sm._member_catalog(self.read(admin_url, 'postgres', sm.MEMBER_SQL))
        acls = {db: [_dl85_acl({'schema': 'public', 'nspacl': None, 'relname': n,
                                'relacl': None, 'owner': 'control', 'kind': 'r',
                                'nspoid': 2200, 'reloid': 101 + idx})
                     for idx, n in enumerate(self.read.table_names)]
                for db in ('a', 'views')}
        probed = []

        def read_with_probe(url, db, sql, params=()):
            if sql == 'SELECT current_database()':
                expected_roles = {'postgres': ('control', 'reader'), 'a': ('app',), 'views': ('viewer',)}[db]
                self.assertTrue(any(f'//{role}:' in url for role in expected_roles))
                probed.append((db, url))
                return [{'current_database': db}]
            return self.read(url, db, sql, params)

        with TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp).resolve()
            compose_f = tmp / 'base.yml'
            compose_f.write_text(
                json.dumps({'services': {'postgres': {}, 'redis': {}, 'rustfs': {}, 'rustfs-init': {}, 'mega2': {}}}),
                encoding='utf-8',
            )
            values['compose.file'] = str(compose_f)
            values['deployment.deploy_dir'] = str(tmp)
            root = tmp / 'secrets' / 'demo'
            with patch.object(sm, 'cli_state', return_value=({'values': values}, root)), \
                    patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, '_role_precheck',
                                 return_value=({'absent_dbs': [],
                                                'external_pg_lock_state': {
                                                    'orig_schema_table_acl': acls,
                                                    'orig_default_acl': {db: [] for db in ('a', 'views')},
                                                }},
                                               instances, members)), \
                    patch.object(sm, 'pg_read', side_effect=read_with_probe), \
                    self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_PREPARED_XACTS_PRESENT$'):
                sm.cli(['--non-interactive'])
            self.assertEqual([db for db, _ in probed], ['postgres', 'postgres', 'a', 'views'])
            self.assertFalse(root.parent.exists())

    def test_dl125_sql_adapter_uses_read_only_and_scoped_array(self):
        def query(command, payload, env):
            self.assertEqual(command, ['psql', '-X', '-w', '-qAt', '-v', 'ON_ERROR_STOP=1'])
            self.assertEqual(env['PGUSER'], 'control')
            self.assertEqual(env['PGDATABASE'], 'postgres')
            self.assertNotIn('dummy', payload)
            self.assertTrue(payload.startswith('BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY;'))
            self.assertIn("pg_prepared_xacts WHERE database = ANY(ARRAY['a','views']::name[])", payload)
            self.assertTrue(payload.endswith('ROLLBACK;\n'))
            return '[]'
        with patch.object(sm, 'quiet', side_effect=query):
            rows = sm.pg_read(self.values['database.external_admin_url'], 'postgres', pg.PREPARED, (['a', 'views'],))
        self.assertEqual(rows, [])

    def test_dl125_full_topology_preflight_before_any_write(self):
        values = dict(self.values, **{'deployment.mode': 'megaui',
                      'database.external_megaui_url': 'postgres://web:dummy@pg.invalid/site',
                      'database.external_migrator_url': 'postgres://migrate:dummy@pg.invalid/site',
                      'database.external_db_init_admin_url': 'postgres://init:dummy@pg.invalid/postgres',
                      'database.external_object_owner_role': 'owner'})
        managed = ['app', 'viewer', 'web']
        roles = managed + ['control', 'reader', 'migrate', 'init', 'owner']
        databases = ['a', 'site', 'views']
        priv_map = {'U': 'USAGE', 'r': 'SELECT', 'C': 'CREATE', 'a': 'INSERT', 'w': 'UPDATE', 'd': 'DELETE'}

        def parse_acl(acl_items):
            if acl_items is None:
                return None
            out = []
            for item in acl_items:
                grantee, _, rest = item.partition('=')
                perm, _, grantor = rest.partition('/')
                out.append({
                    'grantee': grantee,
                    'grantor': grantor,
                    'privs': tuple(priv_map[ch] for ch in perm if ch in priv_map),
                })
            return out

        def make_topology():
            role_rows = [_dl85_role(r, login=(r != 'owner'), connlimit=-1) for r in roles]
            member_rows = (
                [_dl85_member('control', r, admin=True, inherit=False) for r in managed]
                + [_dl85_member('control', 'owner', admin=False, inherit=True, set_option=True)]
                + [_dl85_member('control', 'migrate', admin=False, inherit=True, set_option=True)]
                + [_dl85_member('migrate', 'owner', admin=False, inherit=True, set_option=True)]
            )
            db_rows = [_dl85_db(d, direct=roles if d in databases else []) for d in databases + ['B', 'postgres']]
            pub_nspacl = [
                'owner=UC/control', 'reader=U/control', 'app=UC/control',
                'viewer=UC/control', 'web=UC/control', 'migrate=UC/control',
            ]
            acl_rows = [
                _dl85_acl(dict(schema='public', nspacl=pub_nspacl, relname='t',
                               relacl=['reader=r/owner'], owner='owner', kind='r',
                               nspoid=2200, reloid=101)),
                _dl85_acl(dict(schema='public', nspacl=pub_nspacl, relname='s',
                               relacl=['reader=rU/owner'], owner='owner', kind='S',
                               nspoid=2200, reloid=102)),
            ]
            site_default_acls = [
                {'role': r, 'schema': 'public', 'objtype': objt, 'acl': [f'web={bits}/{r}']}
                for r in ('migrate', 'owner') for objt, bits in (('r', 'arwd'), ('S', 'rU'))
            ]
            return role_rows, member_rows, db_rows, acl_rows, site_default_acls

        def run_topology(role_rows, member_rows, db_rows, acl_rows, site_default_acls, *, prepared=()):
            checked = []

            def make_transport():
                def transport(command, payload, env):
                    self.assertEqual(command[0], 'psql')
                    self.assertEqual((env['PGHOST'], env['PGPASSWORD']), ('pg.invalid', 'dummy'))
                    db, user = env['PGDATABASE'], env['PGUSER']
                    self.assertNotIn(db, ('B', 'template1'))
                    self.assertTrue(payload.startswith(('BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY;', 'BEGIN READ ONLY;')))
                    self.assertTrue(payload.endswith('ROLLBACK;\n'))
                    self.assertNotRegex(payload, r'REVOKE|ALTER |GRANT |--enable-row-security|dummy')
                    default_acl_rows = site_default_acls if db == 'site' else []
                    pub_row = acl_rows[0]
                    t_row = next(r for r in acl_rows if r.get('relname') == 't')
                    s_row = next(r for r in acl_rows if r.get('relname') == 's')
                    pub_privs = sm._acl_entry_privs(pub_row['nspacl'])
                    t_privs = sm._acl_entry_privs(t_row['relacl'])

                    if '__dl85_batch__' in payload:
                        self.assertEqual(user, 'control')
                        doc = {}
                        if 'pg_roles' in payload:
                            doc['roles'] = role_rows
                            checked.append((db, sm.ROLE_SQL))
                        if 'pg_auth_members' in payload:
                            doc['members'] = member_rows
                            checked.append((db, sm.MEMBER_SQL))
                        if 'pg_database' in payload:
                            doc['dbs'] = db_rows
                            checked.append((db, sm.DB_SQL))
                        if 'pg_namespace' in payload and 'relacl' in payload:
                            doc['acl'] = acl_rows
                            checked.append((db, sm.ACL_SQL))
                        if 'pg_default_acl' in payload:
                            doc['default_acl'] = default_acl_rows
                        return json.dumps(doc)
                    if 'has_usage' in payload and 'has_create' in payload:
                        self.assertEqual(user, 'control')
                        in_part = payload.split('r.oid IN (', 1)[1].split(')', 1)[0]
                        oid_to_role = {_dl85_role(r)['oid']: r for r in roles}
                        out = []
                        for tok in in_part.split(','):
                            if tok.strip():
                                rname = oid_to_role[int(tok.strip())]
                                rp = pub_privs.get(rname, set())
                                out.append({'role': rname, 'has_usage': 'U' in rp, 'has_create': 'C' in rp})
                        return json.dumps(out)
                    if pg.LOCK_DO in payload:
                        self.assertEqual(user, 'reader')
                        for part in (pg.SCHEMA, pg.TABLES, pg.LOCK_DO):
                            self.assertIn(part, payload)
                        checked.append((db, pg.TABLES))
                        schemas = [{'oid': 2200, 'schema': 'public', 'allowed': 'U' in pub_privs.get('reader', set())}]
                        tables = [dict(
                            oid=101, nspoid=2200, schema='public', name='t', kind='r', populated=True,
                            selectable='r' in t_privs.get('reader', set()),
                            rls=False, force=False, bypass=False, owner=False,
                        )]
                        return '\n'.join(json.dumps(x) for x in (schemas, tables, schemas, tables))
                    if 'SELECT current_database()' in payload:
                        allowed = {
                            'postgres': ('control', 'reader', 'init'),
                            'a': ('app',),
                            'views': ('viewer',),
                            'site': ('web', 'migrate'),
                        }[db]
                        self.assertIn(user, allowed)
                        checked.append((db, 'SELECT current_database()', user))
                        return json.dumps([{'current_database': db}])
                    if pg.RESTORE in payload:
                        self.assertEqual(user, 'control')
                        checked.append((db, pg.RESTORE))
                        role_grants = {
                            m['parent']: {
                                'SET': bool(m['set_option']),
                                'USAGE': bool(m['inherit']),
                                'MEMBER': True,
                            }
                            for m in member_rows if m['member'] == 'control'
                        }
                        schema_create = {(g, 2200, 'CREATE') for g, chars in pub_privs.items() if 'C' in chars}
                        return json.dumps(_eval_restore_sql(
                            db,
                            role_grants=role_grants,
                            schemas=[(2200, 'public', 'control', parse_acl(pub_row['nspacl']))],
                            relations=[
                                (101, 2200, 't', 'r', t_row['owner'], parse_acl(t_row['relacl'])),
                                (102, 2200, 's', 'S', s_row['owner'], parse_acl(s_row['relacl'])),
                            ],
                            schema_create=schema_create,
                            default_acls=[
                                (200 + idx, da['role'], 2200, da['objtype'], parse_acl(da['acl']))
                                for idx, da in enumerate(default_acl_rows)
                            ],
                        ))
                    if pg.SEQUENCES in payload:
                        self.assertEqual(user, 'reader')
                        checked.append((db, pg.SEQUENCES))
                        return json.dumps(_eval_sequences_sql(
                            'reader',
                            schemas=[(2200, 'public', 'control')],
                            relations=[(102, 2200, 's', 'S', s_row['owner'], parse_acl(s_row['relacl']))],
                            has_read_all_data=False,
                        ))
                    queries = {
                        sm.ROLE_SQL: ('control', role_rows),
                        sm.MEMBER_SQL: ('control', member_rows),
                        sm.DB_SQL: ('control', db_rows),
                        sm.ACL_SQL: ('control', acl_rows),
                        sm.CREATE_SQL: ('business', [{'allowed': True}]),
                        sm.DB_CREATE_SQL: ('migrate', [{'allowed': True}]),
                        sm.DEFAULT_ACL_SQL: ('control', default_acl_rows),
                        pg.SERVER_VERSION: ('control', [{'server_version_num': 160000}]),
                        "pg_prepared_xacts WHERE database = ANY(ARRAY['a','site','views']::name[])":
                            ('control', [dict(database=d, gid='test') for d in prepared if d in databases]),
                    }
                    match, = [q for q in queries if q in payload]
                    required, rows = queries[match]
                    if required == 'business':
                        required = {'a': 'app', 'site': 'web', 'views': 'viewer'}[db]
                    self.assertEqual(user, required)
                    checked.append((db, match))
                    return json.dumps(rows)
                return transport

            with patch.object(sm, 'quiet', side_effect=make_transport()):
                return sm.verify_external(values), checked

        role_rows, member_rows, db_rows, acl_rows, site_default_acls = make_topology()
        verified, checked = run_topology(role_rows, member_rows, db_rows, acl_rows, site_default_acls, prepared=['B'])
        self.assertEqual(verified['managed_dbs'], databases)
        for probe in (('postgres', 'SELECT current_database()', 'control'),
                      ('postgres', 'SELECT current_database()', 'reader'),
                      ('postgres', 'SELECT current_database()', 'init'),
                      ('a', 'SELECT current_database()', 'app'),
                      ('views', 'SELECT current_database()', 'viewer'),
                      ('site', 'SELECT current_database()', 'web'),
                      ('site', 'SELECT current_database()', 'migrate')):
            self.assertIn(probe, checked)
        for db in databases:
            for sql in (pg.TABLES, pg.SEQUENCES, pg.RESTORE, sm.ACL_SQL, sm.CREATE_SQL):
                self.assertIn((db, sql), checked)

        # Removing any single required membership, schema, table, or sequence grant must refuse.
        def _drop_nsp_priv(rows, role_name, priv_char):
            out = copy.deepcopy(rows)
            for row in out:
                new_acl = []
                for item in row['nspacl']:
                    if item.startswith(role_name + '='):
                        perms, grantor = item.split('=', 1)[1].split('/', 1)
                        rem = perms.replace(priv_char, '')
                        if rem:
                            new_acl.append(f'{role_name}={rem}/{grantor}')
                    else:
                        new_acl.append(item)
                row['nspacl'] = new_acl
            return out

        def _drop_rel_priv(rows, relname, role_name, priv_char):
            out = copy.deepcopy(rows)
            for row in out:
                if row['relname'] != relname:
                    continue
                new_acl = []
                for item in row['relacl']:
                    if item.startswith(role_name + '='):
                        perms, grantor = item.split('=', 1)[1].split('/', 1)
                        rem = perms.replace(priv_char, '')
                        if rem:
                            new_acl.append(f'{role_name}={rem}/{grantor}')
                    else:
                        new_acl.append(item)
                row['relacl'] = new_acl
            return out

        def _set_edge(rows, mem, par, **updates):
            out = copy.deepcopy(rows)
            for row in out:
                if row['member'] == mem and row['parent'] == par:
                    row.update(updates)
            return out

        removal_cases = (
            ('control_owner_set', _set_edge(member_rows, 'control', 'owner', set_option=False),
             acl_rows, '^BACKUP_CONSISTENCY_UNPROVABLE$'),
            ('control_owner_usage', _set_edge(member_rows, 'control', 'owner', inherit=False),
             acl_rows, '^BACKUP_CONSISTENCY_UNPROVABLE$'),
            ('control_migrate_usage', _set_edge(member_rows, 'control', 'migrate', inherit=False),
             acl_rows, '^BACKUP_CONSISTENCY_UNPROVABLE$'),
            ('migrate_owner_usage', _set_edge(member_rows, 'migrate', 'owner', inherit=False),
             acl_rows, '^EXTERNAL_PG_OWNER_UNREACHABLE$'),
            ('owner_public_create', member_rows,
             _drop_nsp_priv(acl_rows, 'owner', 'C'), '^EXTERNAL_PG_SCHEMA_PRIV_REQUIRED$'),
            ('reader_public_usage', member_rows,
             _drop_nsp_priv(acl_rows, 'reader', 'U'), '^BACKUP_CONSISTENCY_UNPROVABLE$'),
            ('reader_table_select', member_rows,
             _drop_rel_priv(acl_rows, 't', 'reader', 'r'), '^BACKUP_CONSISTENCY_UNPROVABLE$'),
            ('reader_seq_usage', member_rows,
             _drop_rel_priv(acl_rows, 's', 'reader', 'U'), '^BACKUP_CONSISTENCY_UNPROVABLE$'),
            ('reader_seq_select', member_rows,
             _drop_rel_priv(acl_rows, 's', 'reader', 'r'), '^BACKUP_CONSISTENCY_UNPROVABLE$'),
        )
        for label, m_rows, a_rows, expected_code in removal_cases:
            with self.subTest(removed_grant=label):
                with self.assertRaisesRegex(sm.Refusal, expected_code):
                    run_topology(role_rows, m_rows, db_rows, a_rows, site_default_acls, prepared=['B'])

        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_PREPARED_XACTS_PRESENT$'):
            run_topology(role_rows, member_rows, db_rows, acl_rows, site_default_acls, prepared=['B', 'site'])

    def test_dl125_no_fence_on_failure(self):
        from tempfile import TemporaryDirectory
        recorded = []
        state = {'prepared': ['a'], 'seq_usage': True}

        def recording_read(url, db, sql, params=()):
            stmts = list(sql) if isinstance(sql, (list, tuple)) else [sql]
            for s in stmts:
                recorded.append((db, s))
            if sql == 'SELECT current_database()':
                expected_roles = {'postgres': ('control', 'reader'), 'a': ('app',), 'views': ('viewer',)}[db]
                self.assertTrue(any(f'//{role}:' in url for role in expected_roles))
                return [{'current_database': db}]
            if sql == sm.ROLE_SQL:
                return [_dl85_role(r) for r in ('app', 'viewer', 'control', 'reader')]
            if sql == sm.MEMBER_SQL:
                return [_dl85_member('control', p, admin=True, inherit=False) for p in ('app', 'viewer')]
            if sql == sm.DB_SQL:
                return [_dl85_db(name, acl=[], direct=['control', 'reader', 'app', 'viewer'] if name in ('a', 'views') else [])
                        for name in ('a', 'views', 'postgres')]
            if sql == sm.ACL_SQL:
                return [
                    _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 'first', 'relacl': None, 'owner': 'control', 'kind': 'r',
                               'nspoid': 2200, 'reloid': 101}),
                    _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 'first_id_seq', 'relacl': None, 'owner': 'control', 'kind': 'S',
                               'nspoid': 2200, 'reloid': 102}),
                ]
            if sql == sm.CREATE_SQL:
                return [{'allowed': True}]
            if sql == sm.DEFAULT_ACL_SQL:
                return []
            if sql == pg.SERVER_VERSION:
                return [{'server_version_num': 160000}]
            if sql == pg.PREPARED:
                return [{'database': d, 'gid': 'tx1'} for d in state['prepared'] if d in params[0]]
            if isinstance(sql, (list, tuple)):
                schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                tables = [dict(oid=101, nspoid=2200, schema='public', name='first', kind='r', populated=True,
                               selectable=True, rls=False, force=False, bypass=False, owner=False)]
                return [schemas, tables, schemas, tables]
            if sql == pg.RESTORE:
                return [dict(
                    create_db=True, owners=True, acl=True, no_large_objects=True,
                    acls=[
                        _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 'first', 'relacl': None, 'owner': 'control', 'kind': 'r',
                                   'nspoid': 2200, 'reloid': 101}),
                        _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 'first_id_seq', 'relacl': None, 'owner': 'control', 'kind': 'S',
                                   'nspoid': 2200, 'reloid': 102}),
                    ],
                    default_acls=[],
                )]
            if sql == pg.SEQUENCES:
                return [dict(schema='public', name='first_id_seq', usage=state['seq_usage'], selectable=True)]
            raise AssertionError(sql)

        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_PREPARED_XACTS_PRESENT$'):
            sm.external_preflight(self.values, 'storage-only', recording_read)
        self.assertTrue(recorded)
        self.assertFalse(any(kw in s for _, s in recorded for kw in ('REVOKE', 'ALTER ', 'GRANT ', 'DROP ')))

        recorded.clear()
        state['prepared'] = []
        state['seq_usage'] = False
        values = dict(self.values, **{'deployment.mode': 'storage-only', 'database.mode': 'external',
                                      'deployment.project_name': 'demo', 'deployment.non_interactive': True,
                                      'deployment.dry_run': False})
        with TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp).resolve()
            compose_f = tmp / 'base.yml'
            compose_f.write_text(
                json.dumps({'services': {'postgres': {}, 'redis': {}, 'rustfs': {}, 'rustfs-init': {}, 'mega2': {}}}),
                encoding='utf-8',
            )
            values['compose.file'] = str(compose_f)
            values['deployment.deploy_dir'] = str(tmp)
            root = tmp / 'secrets' / 'demo'
            with patch.object(sm, 'cli_state', return_value=({'values': values}, root)), \
                    patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, 'pg_read', side_effect=recording_read), \
                    patch.object(sm, 'prepare') as mock_prepare, \
                    patch.object(sm, 'write_model') as mock_write, \
                    self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                sm.cli(['--non-interactive'])
            mock_prepare.assert_not_called()
            mock_write.assert_not_called()
            self.assertFalse(root.parent.exists())
            self.assertTrue(any(s == pg.SEQUENCES for _, s in recorded))
            self.assertFalse(any(kw in s for _, s in recorded for kw in ('REVOKE', 'ALTER ', 'GRANT ', 'DROP ')))

    def test_dl125_populated_non_owner_schema_requires_control_privileges(self):
        # Codex P1-1: non-inheriting control (SET=True, USAGE=False on schema owner) passes when the
        # non-control schema is empty, but refuses once populated unless control holds USAGE + CREATE
        # on that schema (either via USAGE membership on the schema owner or explicit schema grants).
        schemas = [(2200, 'public', 'control'), (2201, 'extra', 'reader')]

        # Positive: empty non-control schema with SET=True, USAGE=False still passes.
        empty_row = _eval_restore_sql(
            'a',
            role_grants={'reader': {'SET': True, 'USAGE': False}},
            schemas=schemas,
            relations=[(101, 2200, 't', 'r', 'control')],
        )[0]
        self.assertTrue(empty_row['owners'])
        self._run_restore_case(
            role_grants={'reader': {'SET': True, 'USAGE': False}},
            schemas=schemas,
            relations=[(101, 2200, 't', 'r', 'control')],
        )

        # Negative: populated non-control schema across pg_class, pg_proc, standalone pg_type, and
        # pg_statistic_ext refuses when control has SET=True, USAGE=False and no USAGE+CREATE grants.
        for label, extra_kwargs in (
            ('relation_reader', dict(relations=[(102, 2201, 't', 'r', 'reader')])),
            ('relation_control', dict(relations=[(102, 2201, 't', 'r', 'control')])),
            ('routine_reader', dict(relations=[], routines=[(201, 2201, 'f', 'reader')])),
            ('type_reader', dict(relations=[], types=[(301, 2201, 'e', 0, 0, 'reader')])),
            ('statistic_reader', dict(relations=[], statistics_ext=[(401, 2201, 's', 'reader')])),
            ('only_usage', dict(
                relations=[(102, 2201, 't', 'r', 'reader')],
                schema_create={('control', 2201, 'USAGE')},
            )),
            ('only_create', dict(
                relations=[(102, 2201, 't', 'r', 'reader')],
                schema_create={('control', 2201, 'CREATE')},
            )),
        ):
            with self.subTest(label=label):
                row = _eval_restore_sql(
                    'a',
                    role_grants={'reader': {'SET': True, 'USAGE': False}},
                    schemas=schemas,
                    **extra_kwargs,
                )[0]
                self.assertFalse(row['owners'])
                self.assertTrue(row['acl'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        role_grants={'reader': {'SET': True, 'USAGE': False}},
                        schemas=schemas,
                        **extra_kwargs,
                    )

        # Positive: populated schema passes when control has USAGE=True on schema owner (unless revoked)
        # or holds explicit USAGE + CREATE grants on the target schema.
        self._run_restore_case(
            role_grants={'reader': {'SET': True, 'USAGE': True}},
            schemas=schemas,
            relations=[(102, 2201, 't', 'r', 'reader')],
            routines=[(201, 2201, 'f', 'reader')],
            types=[(301, 2201, 'e', 0, 0, 'reader')],
        )
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'reader': {'SET': True, 'USAGE': True}},
                schemas=schemas,
                relations=[(102, 2201, 't', 'r', 'reader')],
                schema_create_revoked={('control', 2201, 'CREATE')},
            )
        # Codex R64 P1-1: source-only GRANT USAGE, CREATE ON SCHEMA extra TO control without
        # USAGE on extra's owner refuses for custom schemas, whereas pre-existing public passes
        # with explicit USAGE + CREATE grants.
        source_only_extra = _eval_restore_sql(
            'a',
            role_grants={'reader': {'SET': True, 'USAGE': False}},
            schemas=schemas,
            relations=[(102, 2201, 't', 'r', 'control')],
            routines=[(201, 2201, 'f', 'reader')],
            schema_create={('control', 2201, 'USAGE'), ('control', 2201, 'CREATE')},
        )[0]
        self.assertFalse(source_only_extra['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'reader': {'SET': True, 'USAGE': False}},
                schemas=schemas,
                relations=[(102, 2201, 't', 'r', 'control')],
                routines=[(201, 2201, 'f', 'reader')],
                schema_create={('control', 2201, 'USAGE'), ('control', 2201, 'CREATE')},
            )
        granted_pub = _eval_restore_sql(
            'a',
            role_grants={'reader': {'SET': True, 'USAGE': False}},
            schemas=[(2200, 'public', 'reader')],
            relations=[(102, 2200, 't', 'r', 'control')],
            routines=[(201, 2200, 'f', 'reader')],
            schema_create={('control', 2200, 'USAGE'), ('control', 2200, 'CREATE')},
        )[0]
        self.assertTrue(granted_pub['owners'])
        self._run_restore_case(
            role_grants={'reader': {'SET': True, 'USAGE': True}},
            schemas=[(2200, 'public', 'control'), (2201, 'extra', 'reader', [{'grantor': 'reader'}])],
            relations=[(102, 2201, 't', 'r', 'reader')],
            schema_create={('control', 2201, 'USAGE'), ('control', 2201, 'CREATE')},
        )

    def test_dl125_relation_schema_create_and_control_usage_pinned(self):
        # Claude R58 P2-1: relation's non-schema-owner relowner must hold schema CREATE.
        schemas_pub = [(2200, 'public', 'control')]
        row_no_rel_create = _eval_restore_sql(
            'a',
            role_grants={'app': {'SET': True, 'USAGE': True}},
            schemas=schemas_pub,
            relations=[(101, 2200, 't', 'r', 'app')],
            schema_create=(),
        )[0]
        self.assertFalse(row_no_rel_create['owners'])
        self.assertTrue(row_no_rel_create['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'app': {'SET': True, 'USAGE': True}},
                schemas=schemas_pub,
                relations=[(101, 2200, 't', 'r', 'app')],
                schema_create=(),
            )
        self._run_restore_case(
            role_grants={'app': {'SET': True, 'USAGE': True}},
            schemas=schemas_pub,
            relations=[(101, 2200, 't', 'r', 'app')],
            schema_create={('app', 2200, 'CREATE')},
        )

        # Claude R58 P2-2: control holding schema CREATE without USAGE on a populated
        # non-owner schema must refuse even when the relation itself is owned by control;
        # pre-existing public passes once USAGE+CREATE are granted, while custom schema extra
        # still refuses unless control inherits reader (USAGE).
        schemas_pub_reader = [(2200, 'public', 'reader')]
        row_no_ctl_usage = _eval_restore_sql(
            'a',
            role_grants={'reader': {'SET': True, 'USAGE': False}},
            schemas=schemas_pub_reader,
            relations=[(102, 2200, 't', 'r', 'control')],
            schema_create={('control', 2200, 'CREATE')},
        )[0]
        self.assertFalse(row_no_ctl_usage['owners'])
        self.assertTrue(row_no_ctl_usage['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'reader': {'SET': True, 'USAGE': False}},
                schemas=schemas_pub_reader,
                relations=[(102, 2200, 't', 'r', 'control')],
                schema_create={('control', 2200, 'CREATE')},
            )
        self._run_restore_case(
            role_grants={'reader': {'SET': True, 'USAGE': False}},
            schemas=schemas_pub_reader,
            relations=[(102, 2200, 't', 'r', 'control')],
            schema_create={('control', 2200, 'USAGE'), ('control', 2200, 'CREATE')},
        )

    def test_dl125_independently_owned_catalogs_and_foreign_servers(self):
        # Codex P1-2: two otherwise identical passing database fixtures differing ONLY in
        # pg_foreign_server (standalone foreign server owned outside control's SET/USAGE with
        # non-NULL srvacl granting USAGE to a third role) must pass vs refuse.
        base_case = dict(
            role_grants={},
            schemas=[(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'control')],
            relations=[(101, 2200, 't', 'r', 'control')],
        )
        self._run_restore_case(**base_case)

        foreign_srv_case = dict(
            base_case,
            foreign_servers=[(401, 'srv_ext', 'srv_other', [{'grantee': 'third', 'grantor': 'srv_other'}])],
        )
        bad_row = _eval_restore_sql('a', **foreign_srv_case)[0]
        self.assertFalse(bad_row['owners'])
        self.assertFalse(bad_row['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(**foreign_srv_case)

        # Foreign server owned by SET=True, USAGE=False role: NULL ACL passes, non-NULL srvacl refuses.
        self._run_restore_case(
            role_grants={'srv_role': {'SET': True, 'USAGE': False}},
            schemas=base_case['schemas'],
            relations=base_case['relations'],
            foreign_servers=[(401, 'srv_ext', 'srv_role', None)],
        )
        no_usage_acl = _eval_restore_sql(
            'a',
            role_grants={'srv_role': {'SET': True, 'USAGE': False}},
            schemas=base_case['schemas'],
            relations=base_case['relations'],
            foreign_servers=[(401, 'srv_ext', 'srv_role', [{'grantee': 'third', 'grantor': 'srv_role'}])],
        )[0]
        self.assertTrue(no_usage_acl['owners'])
        self.assertFalse(no_usage_acl['acl'])

        # Delegated grantor in srvacl refuses even when SET+USAGE hold; owner/control grantors pass.
        delegated_srv = _eval_restore_sql(
            'a',
            role_grants={'srv_role': {'SET': True, 'USAGE': True}, 'broker': {'SET': True, 'USAGE': True}},
            schemas=base_case['schemas'],
            relations=base_case['relations'],
            foreign_servers=[(401, 'srv_ext', 'srv_role', [{'grantee': 'third', 'grantor': 'broker'}])],
        )[0]
        self.assertTrue(delegated_srv['owners'])
        self.assertFalse(delegated_srv['acl'])
        self._run_restore_case(
            role_grants={'srv_role': {'SET': True, 'USAGE': True}},
            schemas=base_case['schemas'],
            relations=base_case['relations'],
            foreign_servers=[(401, 'srv_ext', 'srv_role', [{'grantee': 'third', 'grantor': 'srv_role'}])],
        )

        # Coverage for pg_foreign_data_wrapper, pg_event_trigger, pg_publication, pg_language,
        # and schema-qualified catalogs (pg_statistic_ext, pg_collation, pg_conversion,
        # pg_operator, pg_opclass, pg_opfamily, pg_ts_config, pg_ts_dict).
        self._run_restore_case(
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=base_case['schemas'],
            relations=base_case['relations'],
            languages=[
                (12, 'internal', 'postgres_super', None),
                (13632, 'plpgsql', 'postgres_super', None),
                (16401, 'plpython3u', 'postgres_super', None),
            ],
            fdws=[(16402, 'ext_fdw', 'postgres_super', None)],
            collations=[(16403, 11, 'pg_c', 'postgres_super')],
            operators=[(16404, 11, 'pg_eq', 'postgres_super')],
            depends=[('pg_language', 16401, 'e'), ('pg_foreign_data_wrapper', 16402, 'e')],
        )
        for label, extra_kwargs in (
            ('fdw_owner', dict(fdws=[(16410, 'fdw1', 'other', None)])),
            ('fdw_control_standalone', dict(fdws=[(16410, 'fdw1', 'control', None)])),
            ('fdw_acl', dict(
                fdws=[(16410, 'fdw1', 'control', [{'grantor': 'broker'}])],
                depends=[('pg_foreign_data_wrapper', 16410, 'e')],
            )),
            ('event_trigger', dict(event_triggers=[(16411, 'evt1', 'other')])),
            ('event_trigger_control_standalone', dict(event_triggers=[(16411, 'evt1', 'control')])),
            ('publication', dict(publications=[(16412, 'pub1', 'other')])),
            ('publication_all_tables', dict(publications=[(16412, 'pub_all', 'control', True)])),
            ('publication_schema_wide_pg15', dict(
                publications=[(16412, 'pub_sch', 'control', False)],
                publication_namespaces=[(16412, 2200)],
                server_version_num='150000',
            )),
            ('user_lang_owner', dict(languages=[(16413, 'mylang', 'other', None)])),
            ('user_lang_control_standalone', dict(languages=[(16413, 'mylang', 'control', None)])),
            ('lang_acl', dict(languages=[(13632, 'plpgsql', 'postgres_super', [{'grantor': 'postgres_super'}])])),
            ('statistic_ext', dict(statistics_ext=[(16414, 2200, 'stx1', 'other')])),
            ('collation', dict(collations=[(16415, 2200, 'col1', 'other')])),
            ('conversion', dict(conversions=[(16416, 2200, 'conv1', 'other')])),
            ('operator', dict(operators=[(16417, 2200, '===', 'other')])),
            ('opclass', dict(opclasses=[(16418, 2200, 'opc1', 'other')])),
            ('opclass_control_standalone', dict(opclasses=[(16418, 2200, 'opc1', 'control')])),
            ('opfamily', dict(opfamilies=[(16419, 2200, 'opf1', 'other')])),
            ('opfamily_control_standalone', dict(opfamilies=[(16419, 2200, 'opf1', 'control')])),
            ('ts_config', dict(ts_configs=[(16420, 2200, 'cfg1', 'other')])),
            ('ts_dict', dict(ts_dicts=[(16421, 2200, 'dct1', 'other')])),
        ):
            with self.subTest(catalog=label), \
                    self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                self._run_restore_case(**dict(base_case, **extra_kwargs))

        # Codex R16 P1 / Claude R16 P2-1: standalone superuser-required objects owned by control
        # still fail RESTORE.owners because a non-superuser control role cannot recreate or alter them.
        for label, extra_kwargs in (
            ('fdw', dict(fdws=[(16410, 'fdw1', 'control', None)])),
            ('event_trigger', dict(event_triggers=[(16411, 'evt1', 'control')])),
            ('opclass', dict(opclasses=[(16418, 2200, 'opc1', 'control')])),
            ('opfamily', dict(opfamilies=[(16419, 2200, 'opf1', 'control')])),
            ('language', dict(languages=[(16413, 'mylang', 'control', None)])),
            ('publication_all_tables', dict(publications=[(16412, 'pub_all', 'control', True)])),
            ('publication_schema_wide', dict(
                publications=[(16412, 'pub_sch', 'control', False)],
                publication_namespaces=[(16412, 2200)],
                server_version_num='150000',
            )),
        ):
            with self.subTest(standalone_superuser_obj=label):
                row = _eval_restore_sql('a', **dict(base_case, **extra_kwargs))[0]
                self.assertFalse(row['owners'])
                self.assertTrue(row['acl'])

        # Positive: extension-owned superuser catalogs (with default NULL ACLs) + control-owned
        # non-superuser catalogs (including non-extension non-NULL ACLs) pass.
        self._run_restore_case(
            **dict(
                base_case,
                role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
                fdws=[(16410, 'fdw1', 'postgres_super', None)],
                foreign_servers=[(16411, 'srv1', 'control', [{'grantor': 'control'}], 16410)],
                event_triggers=[(16412, 'evt1', 'postgres_super')],
                publications=[(16413, 'pub1', 'control')],
                languages=[(13632, 'plpgsql', 'control', [{'grantor': 'control'}]),
                           (16414, 'mylang', 'postgres_super', None)],
                statistics_ext=[(16415, 2200, 'stx1', 'control')],
                collations=[(16416, 2200, 'col1', 'control')],
                conversions=[(16417, 2200, 'conv1', 'control')],
                operators=[(16418, 2200, '===', 'control')],
                opclasses=[(16419, 2200, 'opc1', 'postgres_super')],
                opfamilies=[(16420, 2200, 'opf1', 'postgres_super')],
                ts_configs=[(16421, 2200, 'cfg1', 'control')],
                ts_dicts=[(16422, 2200, 'dct1', 'control')],
                depends=[
                    ('pg_foreign_data_wrapper', 16410, 'e'),
                    ('pg_event_trigger', 16412, 'e'),
                    ('pg_language', 16414, 'e'),
                    ('pg_opclass', 16419, 'e'),
                    ('pg_opfamily', 16420, 'e'),
                ],
            )
        )

    def test_dl125_foreign_server_requires_fdw_usage_for_control_and_srvowner(self):
        # Codex R12 P1: a non-extension foreign server is unrestorable unless both the
        # control/restore role and the target srvowner hold effective USAGE on srvfdw.
        # Vary ONLY those two FDW USAGE grants, including a preinstalled extension
        # postgres_fdw with default NULL fdwacl and control holding SET on srv_role.
        self.assertIn('has_foreign_data_wrapper_privilege(current_user, fdw.oid, \'USAGE\')', pg.RESTORE)
        self.assertIn('has_foreign_data_wrapper_privilege(srv.srvowner, fdw.oid, \'USAGE\')', pg.RESTORE)
        self.assertIn('srv.srvfdw', pg.RESTORE)

        base_case = dict(
            role_grants={'srv_role': {'SET': True, 'USAGE': False}},
            schemas=[(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'control')],
            relations=[(101, 2200, 't', 'r', 'control')],
            fdws=[(16402, 'postgres_fdw', 'postgres_super', None)],
            foreign_servers=[(401, 'srv_ext', 'srv_role', None, 16402)],
            depends=[('pg_foreign_data_wrapper', 16402, 'e')],
        )

        both_usage = dict(base_case, fdw_usage=(('control', 16402), ('srv_role', 16402)))
        both_row = _eval_restore_sql('a', **both_usage)[0]
        self.assertTrue(both_row['owners'])
        self.assertTrue(both_row['acl'])
        self._run_restore_case(**both_usage)

        no_usage = dict(base_case, fdw_usage=())
        no_usage_row = _eval_restore_sql('a', **no_usage)[0]
        self.assertFalse(no_usage_row['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(**no_usage)

        control_only = dict(base_case, fdw_usage=(('control', 16402),))
        control_only_row = _eval_restore_sql('a', **control_only)[0]
        self.assertFalse(control_only_row['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(**control_only)

        srvowner_only = dict(base_case, fdw_usage=(('srv_role', 16402),))
        srvowner_only_row = _eval_restore_sql('a', **srvowner_only)[0]
        self.assertFalse(srvowner_only_row['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(**srvowner_only)

        # Extension-owned servers stay exempt from the owner/USAGE replay check.
        self._run_restore_case(
            role_grants={'postgres_super': {'SET': False, 'USAGE': False},
                         'srv_role': {'SET': True, 'USAGE': False}},
            schemas=base_case['schemas'],
            relations=base_case['relations'],
            fdws=base_case['fdws'],
            foreign_servers=[(16430, 'ext_srv', 'postgres_super', None, 16402)],
            depends=[('pg_foreign_data_wrapper', 16402, 'e'),
                     ('pg_foreign_server', 16430, 'e')],
            fdw_usage=(),
        )

    def test_dl125_extension_member_acl_requires_schema_usage(self):
        # Codex R9 P1 + Codex R65 P1: extension member objects (deptype='e') remain exempt from
        # ownership transfer when ACLs are NULL, but ANY non-NULL ACL on an extension member is
        # conservatively refused outright (even when source-owned by control and control holds
        # schema USAGE) because pg_dump omits ALTER ... OWNER TO for extension members and a fresh
        # target CREATE EXTENSION recreates them under the target bootstrap owner.
        schemas = [(2200, 'public', 'control'), (2201, 'extra', 'reader')]
        base_rels = [(101, 2200, 't', 'r', 'control')]
        acl_item = [{'grantor': 'control', 'grantee': 'reader'}]

        # Exact Codex R9 P1 reproduction: extension routine owned by control in schema owned by
        # reader (SET=True, USAGE=False) with non-NULL proacl must refuse with acl=False.
        repro_row = _eval_restore_sql(
            'a',
            role_grants={'reader': {'SET': True, 'USAGE': False}},
            schemas=schemas,
            relations=base_rels,
            routines=[(201, 2201, 'f', 'control', acl_item)],
            depends=[('pg_proc', 201, 'e')],
        )[0]
        self.assertTrue(repro_row['owners'])
        self.assertFalse(repro_row['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'reader': {'SET': True, 'USAGE': False}},
                schemas=schemas,
                relations=base_rels,
                routines=[(201, 2201, 'f', 'control', acl_item)],
                depends=[('pg_proc', 201, 'e')],
            )

        # Codex R65 P1: granting control effective USAGE on extra (explicitly or via USAGE
        # membership on schema owner reader) STILL refuses when the routine is an extension member
        # with non-NULL proacl, whereas a non-extension routine owned by control passes.
        for grant_label, extra_grants in (
            ('explicit_schema_usage', dict(
                role_grants={'reader': {'SET': True, 'USAGE': False}},
                schema_create={('control', 2201, 'USAGE')},
            )),
            ('inherited_schema_owner_usage', dict(
                role_grants={'reader': {'SET': True, 'USAGE': True}},
            )),
        ):
            with self.subTest(grant_label=grant_label):
                ext_row = _eval_restore_sql(
                    'a',
                    schemas=schemas,
                    relations=base_rels,
                    routines=[(201, 2201, 'f', 'control', acl_item)],
                    depends=[('pg_proc', 201, 'e')],
                    **extra_grants,
                )[0]
                self.assertTrue(ext_row['owners'])
                self.assertFalse(ext_row['acl'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        schemas=schemas,
                        relations=base_rels,
                        routines=[(201, 2201, 'f', 'control', acl_item)],
                        depends=[('pg_proc', 201, 'e')],
                        **extra_grants,
                    )

        # Non-extension routine owned by control with non-NULL proacl still requires schema USAGE
        # and passes once control holds schema USAGE.
        self._run_restore_case(
            role_grants={'reader': {'SET': True, 'USAGE': True}},
            schemas=schemas,
            relations=base_rels,
            schema_create={('control', 2201, 'CREATE')},
            routines=[(201, 2201, 'f', 'control', acl_item)],
        )

        # Same conservative refusal holds for extension members across pg_class, pg_attribute,
        # and pg_type, even when owned by control and schema USAGE holds.
        for label, extra_kwargs in (
            ('relation_ext_acl', dict(
                relations=base_rels + [(102, 2201, 'ext_tbl', 'r', 'control', acl_item)],
                depends=[('pg_class', 102, 'e')],
            )),
            ('column_ext_acl', dict(
                relations=base_rels + [(102, 2201, 'ext_tbl', 'r', 'control')],
                columns=[(102, 'col1', 1, False, acl_item)],
                depends=[('pg_class', 102, 'e')],
            )),
            ('type_ext_acl', dict(
                relations=base_rels,
                types=[(301, 2201, 'ext_type', 0, 0, 'control', acl_item)],
                depends=[('pg_type', 301, 'e')],
            )),
        ):
            with self.subTest(label=label):
                for grant_kw in ({}, {'schema_create': {('control', 2201, 'USAGE')}}):
                    bad_row = _eval_restore_sql(
                        'a',
                        role_grants={'reader': {'SET': True, 'USAGE': False}},
                        schemas=schemas,
                        **grant_kw,
                        **extra_kwargs,
                    )[0]
                    self.assertTrue(bad_row['owners'])
                    self.assertFalse(bad_row['acl'])
                    with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                        self._run_restore_case(
                            role_grants={'reader': {'SET': True, 'USAGE': False}},
                            schemas=schemas,
                            **grant_kw,
                            **extra_kwargs,
                        )

    def test_dl125_extension_member_non_null_acl_always_refused(self):
        # Codex R65 P1 regression:
        # (a) Stock extension members with NULL ACLs (e.g. pg_trgm in mega2_extensions, plus
        #     internal deptype='i' range constructor) pass cleanly;
        # (b) Source control-owned extension members with non-NULL ACLs across ALL 8 ACL catalogs
        #     (proacl for 'e' and 'i', relacl, attacl, typacl for pg_type 'e' and composite
        #     typrelid pg_class 'e', nspacl, fdwacl, srvacl, lanacl) refuse with acl=False;
        # (c) Identical non-extension objects owned by control with non-NULL ACLs pass cleanly.
        acl_item = [{'grantor': 'control', 'grantee': 'app'}]
        stock_schemas = [(2200, 'public', 'control'), (2201, 'mega2_extensions', 'control')]
        stock_rels = [
            (101, 2200, 't', 'r', 'control'),
            (102, 2201, 'ext_tbl', 'r', 'control'),
            (103, 2201, 'ext_comp', 'c', 'control', None, 302),
        ]
        stock_cols = [(102, 'col1', 1, False, None)]
        stock_procs = [
            (201, 2201, 'similarity', 'postgres_super', None),
            (202, 2200, 'int_range', 'postgres_super', None, 12),
        ]
        stock_types = [
            (301, 2201, 'gtrgm', 0, 0, 'postgres_super', None),
            (302, 2201, 'ext_comp', 103, 0, 'postgres_super', None, 'c'),
        ]
        stock_deps = [
            ('pg_namespace', 2201, 'e'),
            ('pg_class', 102, 'e'),
            ('pg_proc', 201, 'e'),
            ('pg_proc', 202, 'i'),
            ('pg_type', 301, 'e'),
            ('pg_type', 302, 'e'),
            ('pg_foreign_data_wrapper', 16440, 'e'),
            ('pg_foreign_server', 16441, 'e'),
            ('pg_language', 16442, 'e'),
        ]
        stock_row = _eval_restore_sql(
            'a',
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=stock_schemas,
            relations=stock_rels,
            columns=stock_cols,
            languages=[(12, 'internal', 'postgres_super', None, False),
                       (16442, 'ext_lang', 'postgres_super', None, True)],
            routines=stock_procs,
            types=stock_types,
            fdws=[(16440, 'ext_fdw', 'postgres_super', None)],
            foreign_servers=[(16441, 'ext_srv', 'postgres_super', None, 16440)],
            depends=stock_deps,
        )[0]
        self.assertTrue(stock_row['owners'])
        self.assertTrue(stock_row['acl'])
        self._run_restore_case(
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=stock_schemas,
            relations=stock_rels,
            columns=stock_cols,
            languages=[(12, 'internal', 'postgres_super', None, False),
                       (16442, 'ext_lang', 'postgres_super', None, True)],
            routines=stock_procs,
            types=stock_types,
            fdws=[(16440, 'ext_fdw', 'postgres_super', None)],
            foreign_servers=[(16441, 'ext_srv', 'postgres_super', None, 16440)],
            depends=stock_deps,
        )

        # (b) Every ACL catalog with a non-NULL ACL on a control-owned extension member refuses.
        base_schemas = [(2200, 'public', 'control')]
        base_rels = [(101, 2200, 't', 'r', 'control')]
        for label, case_kwargs in (
            ('proacl_ext', dict(
                schemas=stock_schemas,
                relations=base_rels,
                routines=[(201, 2201, 'similarity', 'control', acl_item)],
                depends=[('pg_proc', 201, 'e')],
            )),
            ('proacl_internal', dict(
                schemas=base_schemas,
                relations=base_rels,
                languages=[(12, 'internal', 'postgres_super', None, False)],
                routines=[(202, 2200, 'int_range', 'control', acl_item, 12)],
                depends=[('pg_proc', 202, 'i')],
            )),
            ('relacl_ext', dict(
                schemas=stock_schemas,
                relations=base_rels + [(102, 2201, 'ext_tbl', 'r', 'control', acl_item)],
                depends=[('pg_class', 102, 'e')],
            )),
            ('attacl_ext', dict(
                schemas=stock_schemas,
                relations=base_rels + [(102, 2201, 'ext_tbl', 'r', 'control')],
                columns=[(102, 'col1', 1, False, acl_item)],
                depends=[('pg_class', 102, 'e')],
            )),
            ('typacl_ext', dict(
                schemas=stock_schemas,
                relations=base_rels,
                types=[(301, 2201, 'gtrgm', 0, 0, 'control', acl_item)],
                depends=[('pg_type', 301, 'e')],
            )),
            ('typacl_comp_rel_ext', dict(
                schemas=stock_schemas,
                relations=base_rels + [(103, 2201, 'ext_comp', 'c', 'control', None, 302)],
                types=[(302, 2201, 'ext_comp', 103, 0, 'control', acl_item, 'c')],
                depends=[('pg_class', 103, 'e')],
            )),
            ('nspacl_ext', dict(
                schemas=[(2200, 'public', 'control'), (2201, 'mega2_extensions', 'control', acl_item)],
                relations=base_rels,
                depends=[('pg_namespace', 2201, 'e')],
            )),
            ('fdwacl_ext', dict(
                schemas=base_schemas,
                relations=base_rels,
                fdws=[(16440, 'ext_fdw', 'control', acl_item)],
                depends=[('pg_foreign_data_wrapper', 16440, 'e')],
            )),
            ('srvacl_ext', dict(
                schemas=base_schemas,
                relations=base_rels,
                fdws=[(16440, 'ext_fdw', 'postgres_super', None)],
                foreign_servers=[(16441, 'ext_srv', 'control', acl_item, 16440)],
                depends=[('pg_foreign_data_wrapper', 16440, 'e'),
                         ('pg_foreign_server', 16441, 'e')],
            )),
            ('lanacl_ext', dict(
                schemas=base_schemas,
                relations=base_rels,
                languages=[(16442, 'ext_lang', 'control', acl_item, True)],
                depends=[('pg_language', 16442, 'e')],
            )),
        ):
            with self.subTest(ext_non_null_acl=label):
                row = _eval_restore_sql(
                    'a',
                    role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
                    **case_kwargs,
                )[0]
                self.assertTrue(row['owners'])
                self.assertFalse(row['acl'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
                        **case_kwargs,
                    )

        # (c) Non-extension control-owned objects with non-NULL ACLs pass cleanly across all
        # non-superuser-restorable ACL catalogs (nspacl, relacl, attacl, proacl, typacl standalone
        # and composite, srvacl, and builtin lanacl).
        non_ext_row = _eval_restore_sql(
            'a',
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=[(2200, 'public', 'control', acl_item), (2201, 'custom', 'control', acl_item)],
            relations=[
                (101, 2200, 't', 'r', 'control', acl_item),
                (103, 2201, 'user_comp', 'c', 'control', None, 302),
            ],
            columns=[(101, 'col1', 1, False, acl_item)],
            routines=[(201, 2201, 'user_fn', 'control', acl_item)],
            types=[
                (301, 2201, 'user_enum', 0, 0, 'control', acl_item),
                (302, 2201, 'user_comp', 103, 0, 'control', acl_item, 'c'),
            ],
            fdws=[(16440, 'ext_fdw', 'postgres_super', None)],
            foreign_servers=[(16441, 'user_srv', 'control', acl_item, 16440)],
            languages=[(13632, 'plpgsql', 'control', acl_item, True)],
            depends=[('pg_foreign_data_wrapper', 16440, 'e')],
        )[0]
        self.assertTrue(non_ext_row['owners'])
        self.assertTrue(non_ext_row['acl'])
        self._run_restore_case(
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=[(2200, 'public', 'control', acl_item), (2201, 'custom', 'control', acl_item)],
            relations=[
                (101, 2200, 't', 'r', 'control', acl_item),
                (103, 2201, 'user_comp', 'c', 'control', None, 302),
            ],
            columns=[(101, 'col1', 1, False, acl_item)],
            routines=[(201, 2201, 'user_fn', 'control', acl_item)],
            types=[
                (301, 2201, 'user_enum', 0, 0, 'control', acl_item),
                (302, 2201, 'user_comp', 103, 0, 'control', acl_item, 'c'),
            ],
            fdws=[(16440, 'ext_fdw', 'postgres_super', None)],
            foreign_servers=[(16441, 'user_srv', 'control', acl_item, 16440)],
            languages=[(13632, 'plpgsql', 'control', acl_item, True)],
            depends=[('pg_foreign_data_wrapper', 16440, 'e')],
        )

    def test_dl125_pg_catalog_extension_member_acl_refused_both_versions(self):
        # Codex R67 P1 + Codex R71 P1 + Codex R72 P1 + Claude R72 P1-1/P1-2 regression:
        # extension members installed in pg_catalog or information_schema must still refuse on ANY
        # non-NULL ACL across pg_proc ('e' and 'i'), pg_class ('e'), pg_attribute (on 'e' relation),
        # and pg_type ('e' standalone and composite typrelid 'e') on both PG14 and PG16+;
        # pg_dump-skipped non-extension information_schema / pg_toast / pg_temp built-ins (with ZERO
        # pg_init_privs rows) and unchanged stock pg_catalog built-ins (matching pg_init_privs, with
        # column privileges keyed under classoid='pg_class', or NULL with no pg_init_privs row) pass,
        # whereas modified pg_catalog built-in ACLs refuse unless replayable.
        super_acl = [{'grantor': 'postgres_super', 'grantee': 'app', 'privs': ('EXECUTE',)}]
        extra_proc_acl = [
            {'grantor': 'postgres_super', 'grantee': 'app', 'privs': ('EXECUTE',)},
            {'grantor': 'postgres_super', 'grantee': 'viewer', 'privs': ('EXECUTE',)},
        ]
        revoke_public_acl = [{'grantor': 'postgres_super', 'grantee': 'postgres_super', 'privs': ('EXECUTE',)}]
        rel_acl = [{'grantor': 'postgres_super', 'grantee': 'app', 'privs': ('SELECT',)}]
        extra_rel_acl = [
            {'grantor': 'postgres_super', 'grantee': 'app', 'privs': ('SELECT',)},
            {'grantor': 'postgres_super', 'grantee': 'viewer', 'privs': ('SELECT',)},
        ]
        role_grants = {'postgres_super': {'SET': False, 'MEMBER': False, 'USAGE': False}}
        stock_schemas = [
            (11, 'pg_catalog', 'postgres_super', rel_acl),
            (12000, 'information_schema', 'postgres_super', rel_acl),
            (99, 'pg_toast', 'postgres_super', None),
            (2200, 'public', 'control'),
        ]
        stock_rels = [
            (10, 11, 'pg_class', 'r', 'postgres_super', rel_acl),
            (11, 12000, 'tables', 'v', 'postgres_super', rel_acl),
            (12, 11, 'pg_default_rel', 'r', 'postgres_super', None),
            (13, 11, 'pg_default_seq', 'S', 'postgres_super', None),
            (101, 2200, 't', 'r', 'control'),
            (102, 11, 'ext_cat_tbl', 'r', 'postgres_super', None),
            (103, 11, 'ext_cat_comp', 'c', 'postgres_super', None, 302),
        ]
        stock_cols = [
            (10, 'relname', 1, False, rel_acl),
            (12, 'default_col', 1, False, None),
            (102, 'col1', 1, False, None),
        ]
        stock_procs = [
            (201, 11, 'pg_version', 'postgres_super', super_acl, 12),
            (202, 12000, '_pg_truetypid', 'postgres_super', super_acl, 14),
            (203, 11, 'pg_sleep', 'postgres_super', None, 12),
            (17001, 11, 'digest', 'postgres_super', None, 14),
            (17002, 11, 'ext_range', 'postgres_super', None, 12),
        ]
        stock_types = [
            (23, 11, 'int4', 0, 0, 'postgres_super', rel_acl, 'b'),
            (12010, 12000, 'sql_identifier', 0, 0, 'postgres_super', rel_acl, 'd'),
            (25, 11, 'text', 0, 0, 'postgres_super', None, 'b'),
            (301, 11, 'ext_cat_type', 0, 0, 'postgres_super', None),
            (302, 11, 'ext_cat_comp', 103, 0, 'postgres_super', None, 'c'),
        ]
        stock_deps = [
            ('pg_class', 102, 'e'),
            ('pg_proc', 17001, 'e'),
            ('pg_proc', 17002, 'i'),
            ('pg_type', 301, 'e'),
            ('pg_type', 302, 'e'),
        ]
        stock_init_privs = [
            (11, 'pg_namespace', 0, 'i', rel_acl),
            (10, 'pg_class', 0, 'i', rel_acl),
            (10, 'pg_class', 1, 'i', rel_acl),
            (201, 'pg_proc', 0, 'i', super_acl),
            (23, 'pg_type', 0, 'i', rel_acl),
        ]
        for version in ('140000', '160000'):
            with self.subTest(version=version, case='stock_and_null_ext'):
                ok_row = _eval_restore_sql(
                    'a',
                    server_version_num=version,
                    role_grants=role_grants,
                    schemas=stock_schemas,
                    relations=stock_rels,
                    columns=stock_cols,
                    languages=[(12, 'internal', 'postgres_super', None, False)],
                    routines=stock_procs,
                    types=stock_types,
                    depends=stock_deps,
                    init_privs=stock_init_privs,
                )[0]
                self.assertTrue(ok_row['owners'])
                self.assertTrue(ok_row['acl'])
                self._run_restore_case(
                    server_version_num=version,
                    role_grants=role_grants,
                    schemas=stock_schemas,
                    relations=stock_rels,
                    columns=stock_cols,
                    languages=[(12, 'internal', 'postgres_super', None, False)],
                    routines=stock_procs,
                    types=stock_types,
                    depends=stock_deps,
                    init_privs=stock_init_privs,
                )

            base_schemas = [(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'control')]
            base_rels = [(101, 2200, 't', 'r', 'control')]
            for label, case_kwargs in (
                ('proacl_ext_digest', dict(
                    schemas=base_schemas,
                    relations=base_rels,
                    routines=[(17001, 11, 'digest', 'postgres_super', super_acl)],
                    depends=[('pg_proc', 17001, 'e')],
                )),
                ('proacl_internal_pg_catalog', dict(
                    schemas=base_schemas,
                    relations=base_rels,
                    languages=[(12, 'internal', 'postgres_super', None, False)],
                    routines=[(17002, 11, 'ext_range', 'postgres_super', super_acl, 12)],
                    depends=[('pg_proc', 17002, 'i')],
                )),
                ('relacl_ext_pg_catalog', dict(
                    schemas=base_schemas,
                    relations=base_rels + [(102, 11, 'ext_cat_tbl', 'r', 'postgres_super', rel_acl)],
                    depends=[('pg_class', 102, 'e')],
                )),
                ('attacl_ext_pg_catalog', dict(
                    schemas=base_schemas,
                    relations=base_rels + [(102, 11, 'ext_cat_tbl', 'r', 'postgres_super')],
                    columns=[(102, 'col1', 1, False, rel_acl)],
                    depends=[('pg_class', 102, 'e')],
                )),
                ('typacl_ext_pg_catalog', dict(
                    schemas=base_schemas,
                    relations=base_rels,
                    types=[(301, 11, 'ext_cat_type', 0, 0, 'postgres_super', rel_acl)],
                    depends=[('pg_type', 301, 'e')],
                )),
                ('typacl_comp_rel_ext_pg_catalog', dict(
                    schemas=base_schemas,
                    relations=base_rels + [(103, 11, 'ext_cat_comp', 'c', 'postgres_super', None, 302)],
                    types=[(302, 11, 'ext_cat_comp', 103, 0, 'postgres_super', rel_acl, 'c')],
                    depends=[('pg_class', 103, 'e')],
                )),
                ('builtin_pg_sleep_revoke_public', dict(
                    schemas=base_schemas,
                    relations=base_rels,
                    languages=[(12, 'internal', 'postgres_super', None, False)],
                    routines=[(203, 11, 'pg_sleep', 'postgres_super', revoke_public_acl, 12)],
                )),
                ('builtin_pg_version_extra_grant', dict(
                    schemas=base_schemas,
                    relations=base_rels,
                    languages=[(12, 'internal', 'postgres_super', None, False)],
                    routines=[(201, 11, 'pg_version', 'postgres_super', extra_proc_acl, 12)],
                    init_privs=[(201, 'pg_proc', 0, 'i', super_acl)],
                )),
                ('builtin_pg_version_reset_to_null', dict(
                    schemas=base_schemas,
                    relations=base_rels,
                    languages=[(12, 'internal', 'postgres_super', None, False)],
                    routines=[(201, 11, 'pg_version', 'postgres_super', None, 12)],
                    init_privs=[(201, 'pg_proc', 0, 'i', super_acl)],
                )),
                ('builtin_nspacl_modified', dict(
                    schemas=[(11, 'pg_catalog', 'postgres_super', extra_rel_acl), (2200, 'public', 'control')],
                    relations=base_rels,
                    init_privs=[(11, 'pg_namespace', 0, 'i', rel_acl)],
                )),
                ('builtin_nspacl_reset_to_null', dict(
                    schemas=base_schemas,
                    relations=base_rels,
                    init_privs=[(11, 'pg_namespace', 0, 'i', rel_acl)],
                )),
                ('builtin_relacl_modified', dict(
                    schemas=base_schemas,
                    relations=base_rels + [(10, 11, 'pg_class', 'r', 'postgres_super', extra_rel_acl)],
                    init_privs=[(10, 'pg_class', 0, 'i', rel_acl)],
                )),
                ('builtin_seq_relacl_modified', dict(
                    schemas=base_schemas,
                    relations=base_rels + [(13, 11, 'pg_default_seq', 'S', 'postgres_super', rel_acl)],
                )),
                ('builtin_attacl_modified', dict(
                    schemas=base_schemas,
                    relations=base_rels + [(10, 11, 'pg_class', 'r', 'postgres_super', None)],
                    columns=[(10, 'relname', 1, False, extra_rel_acl)],
                    init_privs=[(10, 'pg_class', 1, 'i', rel_acl)],
                )),
                ('builtin_attacl_reset_to_null', dict(
                    schemas=base_schemas,
                    relations=base_rels + [(10, 11, 'pg_class', 'r', 'postgres_super', None)],
                    columns=[(10, 'relname', 1, False, None)],
                    init_privs=[(10, 'pg_class', 1, 'i', rel_acl)],
                )),
                ('builtin_typacl_modified', dict(
                    schemas=base_schemas,
                    relations=base_rels,
                    types=[(23, 11, 'int4', 0, 0, 'postgres_super', extra_rel_acl, 'b')],
                    init_privs=[(23, 'pg_type', 0, 'i', rel_acl)],
                )),
                ('builtin_typacl_reset_to_null', dict(
                    schemas=base_schemas,
                    relations=base_rels,
                    types=[(23, 11, 'int4', 0, 0, 'postgres_super', None, 'b')],
                    init_privs=[(23, 'pg_type', 0, 'i', rel_acl)],
                )),
            ):
                with self.subTest(version=version, ext_pg_catalog_non_null_acl=label):
                    row = _eval_restore_sql(
                        'a',
                        server_version_num=version,
                        role_grants=role_grants,
                        **case_kwargs,
                    )[0]
                    self.assertTrue(row['owners'])
                    self.assertFalse(row['acl'])
                    with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                        self._run_restore_case(
                            server_version_num=version,
                            role_grants=role_grants,
                            **case_kwargs,
                        )

    def test_dl125_stock_information_schema_and_pg_subscription_column_acls(self):
        # Claude R72 P1-1/P1-2 + Codex R72 P1 regression:
        # 1) Stock information_schema (plus pg_toast/pg_temp) non-extension objects with non-NULL
        #    PUBLIC grants and ZERO pg_init_privs rows pass across PG 15/16/18.
        # 2) Stock pg_catalog.pg_subscription column grants recorded under classoid='pg_class',
        #    objsubid=attnum pass when unchanged and refuse when modified or reset to NULL.
        # 3) Extension-member ACLs in information_schema and pg_catalog remain refused.
        su = 'postgres_super'
        pub_usage = [
            {'grantee': su, 'grantor': su},
            {'grantee': 'PUBLIC', 'grantor': su, 'privs': ('USAGE',)},
        ]
        pub_select = [
            {'grantee': su, 'grantor': su},
            {'grantee': 'PUBLIC', 'grantor': su, 'privs': ('SELECT',)},
        ]
        pub_exec = [
            {'grantee': su, 'grantor': su},
            {'grantee': 'PUBLIC', 'grantor': su, 'privs': ('EXECUTE',)},
        ]
        own_only = [{'grantee': su, 'grantor': su}]
        col_pub = [{'grantee': 'PUBLIC', 'grantor': su, 'privs': ('SELECT',)}]
        col_extra = [
            {'grantee': 'PUBLIC', 'grantor': su, 'privs': ('SELECT',)},
            {'grantee': 'app', 'grantor': su, 'privs': ('SELECT',)},
        ]
        role_grants = {su: {'SET': False, 'MEMBER': False, 'USAGE': False}}
        base_schemas = [
            (11, 'pg_catalog', su, pub_usage),
            (12000, 'information_schema', su, pub_usage),
            (99, 'pg_toast', su, pub_usage),
            (98, 'pg_temp_1', su, pub_usage),
            (2200, 'public', 'control'),
        ]
        base_rels = [
            (6100, 11, 'pg_subscription', 'r', su, own_only),
            (12001, 12000, 'tables', 'v', su, pub_select),
            (9901, 99, 'pg_toast_101', 't', su, pub_select),
            (9801, 98, 'temp_t', 'r', su, pub_select),
            (101, 2200, 't', 'r', 'control'),
        ]
        base_cols = [
            (6100, 'subname', 4, False, col_pub),
            (12001, 'table_name', 3, False, col_pub),
        ]
        base_procs = [
            (12002, 12000, '_pg_truetypid', su, pub_exec, 14),
        ]
        base_types = [
            (12010, 12000, 'sql_identifier', 0, 0, su, pub_usage, 'd'),
        ]
        base_init_privs = [
            (11, 'pg_namespace', 0, 'i', pub_usage),
            (6100, 'pg_class', 0, 'i', own_only),
            (6100, 'pg_class', 4, 'i', col_pub),
        ]
        for version in ('150000', '160000', '180000'):
            with self.subTest(version=version, case='stock_info_schema_and_pg_subscription'):
                ok_row = _eval_restore_sql(
                    'a',
                    server_version_num=version,
                    role_grants=role_grants,
                    schemas=base_schemas,
                    relations=base_rels,
                    columns=base_cols,
                    routines=base_procs,
                    types=base_types,
                    init_privs=base_init_privs,
                )[0]
                self.assertTrue(ok_row['owners'])
                self.assertTrue(ok_row['acl'])
                self._run_restore_case(
                    server_version_num=version,
                    role_grants=role_grants,
                    schemas=base_schemas,
                    relations=base_rels,
                    columns=base_cols,
                    routines=base_procs,
                    types=base_types,
                    init_privs=base_init_privs,
                )

            for label, case_kwargs in (
                ('pg_subscription_attacl_modified', dict(
                    schemas=base_schemas,
                    relations=base_rels,
                    columns=[(6100, 'subname', 4, False, col_extra)],
                    init_privs=base_init_privs,
                )),
                ('pg_subscription_attacl_reset_to_null', dict(
                    schemas=base_schemas,
                    relations=base_rels,
                    columns=[(6100, 'subname', 4, False, None)],
                    init_privs=base_init_privs,
                )),
                ('ext_relacl_in_information_schema', dict(
                    schemas=base_schemas,
                    relations=base_rels + [(12050, 12000, 'ext_info_tbl', 'r', su, pub_select)],
                    columns=base_cols,
                    depends=[('pg_class', 12050, 'e')],
                    init_privs=base_init_privs,
                )),
                ('ext_attacl_in_information_schema', dict(
                    schemas=base_schemas,
                    relations=base_rels + [(12050, 12000, 'ext_info_tbl', 'r', su, None)],
                    columns=base_cols + [(12050, 'c1', 1, False, col_pub)],
                    depends=[('pg_class', 12050, 'e')],
                    init_privs=base_init_privs,
                )),
                ('ext_proacl_in_information_schema', dict(
                    schemas=base_schemas,
                    relations=base_rels,
                    columns=base_cols,
                    routines=base_procs + [(12051, 12000, 'ext_info_fn', su, pub_exec, 14)],
                    depends=[('pg_proc', 12051, 'e')],
                    init_privs=base_init_privs,
                )),
                ('ext_typacl_in_information_schema', dict(
                    schemas=base_schemas,
                    relations=base_rels,
                    columns=base_cols,
                    types=base_types + [(12052, 12000, 'ext_info_type', 0, 0, su, pub_usage)],
                    depends=[('pg_type', 12052, 'e')],
                    init_privs=base_init_privs,
                )),
                ('ext_relacl_in_pg_catalog', dict(
                    schemas=base_schemas,
                    relations=base_rels + [(12060, 11, 'ext_cat_tbl', 'r', su, pub_select)],
                    columns=base_cols,
                    depends=[('pg_class', 12060, 'e')],
                    init_privs=base_init_privs,
                )),
            ):
                with self.subTest(version=version, case=label):
                    row = _eval_restore_sql(
                        'a',
                        server_version_num=version,
                        role_grants=role_grants,
                        **case_kwargs,
                    )[0]
                    self.assertTrue(row['owners'])
                    self.assertFalse(row['acl'])
                    with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                        self._run_restore_case(
                            server_version_num=version,
                            role_grants=role_grants,
                            **case_kwargs,
                        )

    def test_dl125_publication_owner_requires_database_create(self):
        # Codex R10 P1: ALTER PUBLICATION ... OWNER TO requires the prospective owner to hold
        # effective CREATE on the current database in addition to admin SET/MEMBER membership.
        # Codex P1 (R54): FOR ALL TABLES (puballtables=True) and PG15+ schema-wide publications
        # (pg_publication_namespace) require superuser and must refuse with identical grants,
        # while a regular table-scoped publication passes.
        self.assertIn('pub.puballtables', pg.RESTORE)
        self.assertIn('pg_catalog.pg_publication_namespace', pg.RESTORE)
        self.assertNotIn('pg_catalog.pg_publication_namespace', pg.RESTORE_PG14)
        self.assertNotIn('pg_publication_namespace', pg.RESTORE_PG14)
        self.assertIn('pg_catalog.pg_publication_rel', pg.RESTORE)
        self.assertIn('pg_catalog.pg_publication_rel', pg.RESTORE_PG14)

        # Codex R54 P1-1 + Claude R54 P2-1: on PG <= 14 (server_version_num = 140012) where
        # pg_publication_namespace does not exist in the catalog, precheck queries SERVER_VERSION
        # and selects RESTORE_PG14 so queries succeed without referencing pg_publication_namespace.
        pg14_row = _eval_restore_sql(
            'a',
            server_version_num='140012',
            role_grants={'pub_role': {'MEMBER': True, 'USAGE': True}},
            schemas=[(2200, 'public', 'control')],
            relations=[(101, 2200, 't', 'r', 'control')],
            db_create=('control', 'pub_role'),
            publications=[(16413, 'pub1', 'pub_role')],
            publication_rels=[(16413, 101)],
        )[0]
        self.assertTrue(pg14_row['create_db'])
        self.assertTrue(pg14_row['owners'])
        self.assertTrue(pg14_row['acl'])
        self._run_restore_case(
            server_version_num='140012',
            role_grants={'pub_role': {'MEMBER': True, 'USAGE': True}},
            schemas=[(2200, 'public', 'control')],
            relations=[(101, 2200, 't', 'r', 'control')],
            db_create=('control', 'pub_role'),
            publications=[(16413, 'pub1', 'pub_role')],
            publication_rels=[(16413, 101)],
        )

        # Codex R54 P1-2: ordinary publications (pg_publication_rel) require effective USAGE
        # ownership (NOT SET-only!) on BOTH the publication AND every published table.
        for label, pub_owner, tbl_owner, grants in (
            ('set_only_table_owner', 'control', 't_owner', {'t_owner': {'SET': True, 'USAGE': False}}),
            ('set_only_pub_owner', 'pub_owner', 'control', {'pub_owner': {'SET': True, 'USAGE': False}}),
        ):
            with self.subTest(pub_rel_set_only=label):
                row_bad_rel = _eval_restore_sql(
                    'a',
                    server_version_num='160000',
                    role_grants=grants,
                    schemas=[(2200, 'public', 'control')],
                    relations=[(101, 2200, 't', 'r', tbl_owner)],
                    db_create=('control', 'pub_owner'),
                    schema_create={(tbl_owner, 2200, 'CREATE')},
                    publications=[(16413, 'pub1', pub_owner)],
                    publication_rels=[(16413, 101)],
                )[0]
                self.assertTrue(row_bad_rel['create_db'])
                self.assertFalse(row_bad_rel['owners'])
                self.assertTrue(row_bad_rel['acl'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        server_version_num='160000',
                        role_grants=grants,
                        schemas=[(2200, 'public', 'control')],
                        relations=[(101, 2200, 't', 'r', tbl_owner)],
                        db_create=('control', 'pub_owner'),
                        schema_create={(tbl_owner, 2200, 'CREATE')},
                        publications=[(16413, 'pub1', pub_owner)],
                        publication_rels=[(16413, 101)],
                    )

        # Positive control: inheriting t_owner (USAGE=True) passes for pg_publication_rel.
        row_ok_rel = _eval_restore_sql(
            'a',
            server_version_num='160000',
            role_grants={'t_owner': {'SET': True, 'USAGE': True}},
            schemas=[(2200, 'public', 'control')],
            relations=[(101, 2200, 't', 'r', 't_owner')],
            db_create=('control',),
            schema_create={('t_owner', 2200, 'CREATE')},
            publications=[(16413, 'pub1', 'control')],
            publication_rels=[(16413, 101)],
        )[0]
        self.assertTrue(row_ok_rel['owners'])
        self._run_restore_case(
            server_version_num='160000',
            role_grants={'t_owner': {'SET': True, 'USAGE': True}},
            schemas=[(2200, 'public', 'control')],
            relations=[(101, 2200, 't', 'r', 't_owner')],
            db_create=('control',),
            schema_create={('t_owner', 2200, 'CREATE')},
            publications=[(16413, 'pub1', 'control')],
            publication_rels=[(16413, 101)],
        )

        # Claude R59 P2-1: pin pg_has_role(pub.pubowner, 'USAGE') vs 'MEMBER' on FOR TABLE
        # publications when control holds SET=True, MEMBER=True, USAGE=False on pub_owner.
        pub_member_no_usage = dict(
            server_version_num='160000',
            role_grants={'pub_owner': {'SET': True, 'MEMBER': True, 'USAGE': False}},
            schemas=[(2200, 'public', 'control')],
            relations=[(101, 2200, 't', 'r', 'control')],
            db_create=('control', 'pub_owner'),
            publications=[(16413, 'pub1', 'pub_owner')],
            publication_rels=[(16413, 101)],
        )
        row_pub_member_bad = _eval_restore_sql('a', **pub_member_no_usage)[0]
        self.assertTrue(row_pub_member_bad['create_db'])
        self.assertFalse(row_pub_member_bad['owners'])
        self.assertTrue(row_pub_member_bad['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(**pub_member_no_usage)

        pub_member_with_usage = dict(
            pub_member_no_usage,
            role_grants={'pub_owner': {'SET': True, 'MEMBER': True, 'USAGE': True}},
        )
        row_pub_member_ok = _eval_restore_sql('a', **pub_member_with_usage)[0]
        self.assertTrue(row_pub_member_ok['owners'])
        self.assertTrue(row_pub_member_ok['acl'])
        self._run_restore_case(**pub_member_with_usage)

        # Claude R58 P2-3: isolate pg_has_role(c_pub.relowner, 'USAGE') on FOR TABLE
        # publications by publishing an extension-owned table (exempt from relation owner checks).
        row_ext_pub_rel_bad = _eval_restore_sql(
            'a',
            server_version_num='160000',
            role_grants={'t_owner': {'SET': True, 'USAGE': False}},
            schemas=[(2200, 'public', 'control')],
            relations=[(101, 2200, 't', 'r', 't_owner')],
            depends=[('pg_class', 101, 'e')],
            publications=[(16413, 'pub1', 'control')],
            publication_rels=[(16413, 101)],
        )[0]
        self.assertFalse(row_ext_pub_rel_bad['owners'])
        self.assertTrue(row_ext_pub_rel_bad['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                server_version_num='160000',
                role_grants={'t_owner': {'SET': True, 'USAGE': False}},
                schemas=[(2200, 'public', 'control')],
                relations=[(101, 2200, 't', 'r', 't_owner')],
                depends=[('pg_class', 101, 'e')],
                publications=[(16413, 'pub1', 'control')],
                publication_rels=[(16413, 101)],
            )
        self._run_restore_case(
            server_version_num='160000',
            role_grants={'t_owner': {'SET': True, 'USAGE': True}},
            schemas=[(2200, 'public', 'control')],
            relations=[(101, 2200, 't', 'r', 't_owner')],
            depends=[('pg_class', 101, 'e')],
            publications=[(16413, 'pub1', 'control')],
            publication_rels=[(16413, 101)],
        )

        for label, pub_kwargs in (
            ('for_all_tables', dict(publications=[(16413, 'pub_all', 'pub_role', True)])),
            ('schema_wide_pg15', dict(
                publications=[(16413, 'pub_sch', 'pub_role', False)],
                publication_namespaces=[(16413, 2200)],
                server_version_num='150000',
            )),
            ('schema_wide_pg16', dict(
                publications=[(16413, 'pub_sch', 'pub_role', False)],
                publication_namespaces=[(16413, 2200)],
                server_version_num='160000',
            )),
        ):
            with self.subTest(superuser_publication=label):
                row_pub = _eval_restore_sql(
                    'a',
                    role_grants={'pub_role': {'SET': True, 'USAGE': True}},
                    schemas=[(2200, 'public', 'control')],
                    relations=[],
                    db_create=('control', 'pub_role'),
                    **pub_kwargs,
                )[0]
                self.assertTrue(row_pub['create_db'])
                self.assertFalse(row_pub['owners'])
                self.assertTrue(row_pub['acl'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        role_grants={'pub_role': {'SET': True, 'USAGE': True}},
                        schemas=[(2200, 'public', 'control')],
                        relations=[],
                        db_create=('control', 'pub_role'),
                        **pub_kwargs,
                    )

        # Extension-owned FOR ALL TABLES / schema-wide publications stay exempt.
        self._run_restore_case(
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=[(2200, 'public', 'control')],
            relations=[],
            db_create=('control',),
            publications=[(16415, 'ext_all', 'postgres_super', True),
                          (16416, 'ext_sch', 'postgres_super', False)],
            publication_namespaces=[(16416, 2200)],
            depends=[('pg_publication', 16415, 'e'), ('pg_publication', 16416, 'e')],
        )
        row_no_create = _eval_restore_sql(
            'a',
            role_grants={'pub_role': {'SET': True, 'USAGE': True}},
            schemas=[(2200, 'public', 'control')],
            relations=[],
            db_create=('control',),
            publications=[(16413, 'pub1', 'pub_role')],
        )[0]
        self.assertTrue(row_no_create['create_db'])
        self.assertFalse(row_no_create['owners'])
        self.assertTrue(row_no_create['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'pub_role': {'SET': True, 'USAGE': True}},
                schemas=[(2200, 'public', 'control')],
                relations=[],
                db_create=('control',),
                publications=[(16413, 'pub1', 'pub_role')],
            )

        # Even with DB CREATE granted, missing SET membership on pubowner must refuse.
        row_no_set = _eval_restore_sql(
            'a',
            role_grants={'pub_role': {'SET': False, 'USAGE': True}},
            schemas=[(2200, 'public', 'control')],
            relations=[],
            db_create=('control', 'pub_role'),
            publications=[(16413, 'pub1', 'pub_role')],
        )[0]
        self.assertTrue(row_no_set['create_db'])
        self.assertFalse(row_no_set['owners'])
        self.assertTrue(row_no_set['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'pub_role': {'SET': False, 'USAGE': True}},
                schemas=[(2200, 'public', 'control')],
                relations=[],
                db_create=('control', 'pub_role'),
                publications=[(16413, 'pub1', 'pub_role')],
            )

        row_with_create = _eval_restore_sql(
            'a',
            role_grants={'pub_role': {'SET': True, 'USAGE': True}},
            schemas=[(2200, 'public', 'control')],
            relations=[],
            db_create=('control', 'pub_role'),
            publications=[(16413, 'pub1', 'pub_role')],
        )[0]
        self.assertTrue(row_with_create['owners'])
        self._run_restore_case(
            role_grants={'pub_role': {'SET': True, 'USAGE': True}},
            schemas=[(2200, 'public', 'control')],
            relations=[],
            db_create=('control', 'pub_role'),
            publications=[(16413, 'pub1', 'pub_role')],
        )

        # Extension-member publications remain exempt from both SET and DB CREATE checks.
        for owner, grants in (
            ('pub_role', {'pub_role': {'SET': True, 'USAGE': True}}),
            ('postgres_super', {'postgres_super': {'SET': False, 'USAGE': False}}),
        ):
            with self.subTest(ext_pub_owner=owner):
                ext_row = _eval_restore_sql(
                    'a',
                    role_grants=grants,
                    schemas=[(2200, 'public', 'control')],
                    relations=[],
                    db_create=('control',),
                    publications=[(16414, 'ext_pub', owner)],
                    depends=[('pg_publication', 16414, 'e')],
                )[0]
                self.assertTrue(ext_row['owners'])
                self._run_restore_case(
                    role_grants=grants,
                    schemas=[(2200, 'public', 'control')],
                    relations=[],
                    db_create=('control',),
                    publications=[(16414, 'ext_pub', owner)],
                    depends=[('pg_publication', 16414, 'e')],
                )

    def test_dl125_schema_and_db_catalog_owner_acl_predicate_depth(self):
        # Claude R10 P2-1: pin every per-predicate clause across all _schema_obj_owner_check catalogs,
        # db-level extension exclusions, FDW ACL owner USAGE, and language ACL delegated grantor.
        # Put the tested schema object in pre-existing public (2200, owned by pub_owner) and the
        # fixture table t in control-owned extra (2201) so public schema GRANTS isolate each predicate.
        schemas = [(2200, 'public', 'pub_owner'), (2201, 'extra', 'control')]
        relations = [(101, 2201, 't', 'r', 'control')]
        schema_catalogs = (
            ('pg_proc', 'routines', 201, lambda owner: (201, 2200, 'f1', owner)),
            ('pg_statistic_ext', 'statistics_ext', 16414, lambda owner: (16414, 2200, 'stx1', owner)),
            ('pg_collation', 'collations', 16415, lambda owner: (16415, 2200, 'col1', owner)),
            ('pg_conversion', 'conversions', 16416, lambda owner: (16416, 2200, 'conv1', owner)),
            ('pg_operator', 'operators', 16417, lambda owner: (16417, 2200, '===', owner)),
            ('pg_ts_config', 'ts_configs', 16420, lambda owner: (16420, 2200, 'cfg1', owner)),
            ('pg_ts_dict', 'ts_dicts', 16421, lambda owner: (16421, 2200, 'dct1', owner)),
        )
        superuser_schema_catalogs = (
            ('pg_opclass', 'opclasses', 16418, lambda owner: (16418, 2201, 'opc1', owner)),
            ('pg_opfamily', 'opfamilies', 16419, lambda owner: (16419, 2201, 'opf1', owner)),
        )
        all_ok_create = {
            ('control', 2200, 'USAGE'),
            ('control', 2200, 'CREATE'),
            ('obj_owner', 2200, 'CREATE'),
        }

        for cat, kwarg, obj_oid, make_row in schema_catalogs:
            obj_kwargs = {kwarg: [make_row('obj_owner')]}

            # 1. Missing SET refuses even with schema USAGE+CREATE (PG15 MEMBER already pinned on pg_proc).
            with self.subTest(catalog=cat, check='no_set'):
                grants = {'pub_owner': {'SET': True, 'USAGE': False},
                          'obj_owner': {'SET': False, 'USAGE': False}}
                bad = _eval_restore_sql(
                    'a', role_grants=grants,
                    schemas=schemas, relations=relations,
                    schema_create=all_ok_create, **obj_kwargs,
                )[0]
                self.assertFalse(bad['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        role_grants=grants,
                        schemas=schemas, relations=relations,
                        schema_create=all_ok_create, **obj_kwargs,
                    )

            # 1b. Missing current_user schema USAGE refuses even with CREATE and owner CREATE (Claude R16 P2-3).
            with self.subTest(catalog=cat, check='no_cur_usage'):
                grants = {'pub_owner': {'SET': True, 'USAGE': False},
                          'obj_owner': {'SET': True, 'USAGE': False}}
                cur_no_usage = {('control', 2200, 'CREATE'), ('obj_owner', 2200, 'CREATE')}
                bad = _eval_restore_sql(
                    'a', role_grants=grants, schemas=schemas, relations=relations,
                    schema_create=cur_no_usage, **obj_kwargs,
                )[0]
                self.assertFalse(bad['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        role_grants=grants, schemas=schemas, relations=relations,
                        schema_create=cur_no_usage, **obj_kwargs,
                    )

            # 2. Missing current_user schema CREATE refuses even with USAGE and owner CREATE.
            with self.subTest(catalog=cat, check='no_cur_create'):
                grants = {'pub_owner': {'SET': True, 'USAGE': False},
                          'obj_owner': {'SET': True, 'USAGE': False}}
                cur_no_create = {('control', 2200, 'USAGE'), ('obj_owner', 2200, 'CREATE')}
                bad = _eval_restore_sql(
                    'a', role_grants=grants, schemas=schemas, relations=relations,
                    schema_create=cur_no_create, **obj_kwargs,
                )[0]
                self.assertFalse(bad['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        role_grants=grants, schemas=schemas, relations=relations,
                        schema_create=cur_no_create, **obj_kwargs,
                    )

            # 3. Missing object owner schema CREATE refuses even with SET and current_user CREATE.
            with self.subTest(catalog=cat, check='no_owner_create'):
                grants = {'pub_owner': {'SET': True, 'USAGE': False},
                          'obj_owner': {'SET': True, 'USAGE': False}}
                owner_no_create = {('control', 2200, 'USAGE'), ('control', 2200, 'CREATE')}
                bad = _eval_restore_sql(
                    'a', role_grants=grants, schemas=schemas, relations=relations,
                    schema_create=owner_no_create, **obj_kwargs,
                )[0]
                self.assertFalse(bad['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        role_grants=grants, schemas=schemas, relations=relations,
                        schema_create=owner_no_create, **obj_kwargs,
                    )

            # 4. All predicates satisfied passes.
            with self.subTest(catalog=cat, check='positive'):
                grants = {'pub_owner': {'SET': True, 'USAGE': False},
                          'obj_owner': {'SET': True, 'USAGE': False}}
                self._run_restore_case(
                    role_grants=grants, schemas=schemas, relations=relations,
                    schema_create=all_ok_create, **obj_kwargs,
                )

            # 5. Extension member (deptype='e') owned by superuser is excluded from owner checks.
            with self.subTest(catalog=cat, check='ext_excluded'):
                grants = {'pub_owner': {'SET': True, 'USAGE': False},
                          'postgres_super': {'SET': False, 'USAGE': False}}
                ext_kwargs = {kwarg: [make_row('postgres_super')], 'depends': [(cat, obj_oid, 'e')]}
                self._run_restore_case(
                    role_grants=grants, schemas=schemas, relations=relations,
                    **ext_kwargs,
                )

        # Standalone non-extension pg_opclass and pg_opfamily refuse even when owned by control
        # with all schema grants, while extension members (deptype='e') pass.
        for cat, kwarg, obj_oid, make_row in superuser_schema_catalogs:
            with self.subTest(superuser_schema_catalog=cat, check='standalone_refused'):
                grants = {'pub_owner': {'SET': True, 'USAGE': False}}
                standalone_kwargs = {kwarg: [make_row('control')]}
                bad = _eval_restore_sql(
                    'a', role_grants=grants, schemas=schemas, relations=relations,
                    schema_create={('control', 2201, 'USAGE'), ('control', 2201, 'CREATE')},
                    **standalone_kwargs,
                )[0]
                self.assertFalse(bad['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        role_grants=grants, schemas=schemas, relations=relations,
                        schema_create={('control', 2201, 'USAGE'), ('control', 2201, 'CREATE')},
                        **standalone_kwargs,
                    )
            with self.subTest(superuser_schema_catalog=cat, check='ext_excluded'):
                grants = {'pub_owner': {'SET': True, 'USAGE': False},
                          'postgres_super': {'SET': False, 'USAGE': False}}
                self._run_restore_case(
                    role_grants=grants, schemas=schemas, relations=relations,
                    depends=[(cat, obj_oid, 'e')], **{kwarg: [make_row('postgres_super')]},
                )

        # Database-level extension-member exclusions for foreign server, event trigger, publication.
        for label, extra_kwargs in (
            ('srv_ext', dict(
                foreign_servers=[(16430, 'ext_srv', 'postgres_super', None)],
                depends=[('pg_foreign_server', 16430, 'e')],
            )),
            ('evt_ext', dict(
                event_triggers=[(16431, 'ext_evt', 'postgres_super')],
                depends=[('pg_event_trigger', 16431, 'e')],
            )),
            ('pub_ext', dict(
                publications=[(16432, 'ext_pub', 'postgres_super')],
                depends=[('pg_publication', 16432, 'e')],
            )),
        ):
            with self.subTest(db_ext=label):
                self._run_restore_case(
                    role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
                    schemas=[(2200, 'public', 'control')],
                    relations=relations,
                    **extra_kwargs,
                )

        # Extension-member FDW with non-NULL fdwacl refuses on acl even when USAGE=True holds,
        # while NULL fdwacl passes.
        fdw_acl_base = dict(
            schemas=[(2200, 'public', 'control')],
            relations=relations,
            fdws=[(16440, 'fdw1', 'fdw_role', [{'grantor': 'fdw_role', 'grantee': 'third'}])],
            depends=[('pg_foreign_data_wrapper', 16440, 'e')],
        )
        for grants in (
            {'fdw_role': {'SET': True, 'MEMBER': True, 'USAGE': False}},
            {'fdw_role': {'SET': True, 'MEMBER': True, 'USAGE': True}},
        ):
            fdw_bad = _eval_restore_sql('a', role_grants=grants, **fdw_acl_base)[0]
            self.assertTrue(fdw_bad['owners'])
            self.assertFalse(fdw_bad['acl'])
            with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                self._run_restore_case(role_grants=grants, **fdw_acl_base)

        # Extension-owned user language with non-NULL lanacl refuses on acl even when USAGE=True
        # holds; builtin non-extension language (oid < 16384) non-NULL lanacl refuses when
        # SET=True, MEMBER=True, USAGE=False (pinning USAGE vs MEMBER), passes when USAGE=True,
        # and refuses when grantor is delegated.
        ext_lang_acl_base = dict(
            schemas=[(2200, 'public', 'control')],
            relations=relations,
            languages=[(16441, 'mylang', 'lang_role', [{'grantor': 'lang_role', 'grantee': 'third'}])],
            depends=[('pg_language', 16441, 'e')],
        )
        for grants in (
            {'lang_role': {'SET': True, 'MEMBER': True, 'USAGE': False}},
            {'lang_role': {'SET': True, 'MEMBER': True, 'USAGE': True}},
        ):
            ext_lang_bad = _eval_restore_sql('a', role_grants=grants, **ext_lang_acl_base)[0]
            self.assertTrue(ext_lang_bad['owners'])
            self.assertFalse(ext_lang_bad['acl'])
            with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                self._run_restore_case(role_grants=grants, **ext_lang_acl_base)

        lang_acl_base = dict(
            schemas=[(2200, 'public', 'control')],
            relations=relations,
            languages=[(13632, 'plpgsql', 'lang_role', [{'grantor': 'lang_role', 'grantee': 'third'}])],
        )
        lang_no_usage = _eval_restore_sql(
            'a',
            role_grants={'lang_role': {'SET': True, 'MEMBER': True, 'USAGE': False}},
            **lang_acl_base,
        )[0]
        self.assertTrue(lang_no_usage['owners'])
        self.assertFalse(lang_no_usage['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'lang_role': {'SET': True, 'MEMBER': True, 'USAGE': False}},
                **lang_acl_base,
            )
        lang_with_usage = _eval_restore_sql(
            'a',
            role_grants={'lang_role': {'SET': True, 'MEMBER': True, 'USAGE': True}},
            **lang_acl_base,
        )[0]
        self.assertTrue(lang_with_usage['owners'])
        self.assertTrue(lang_with_usage['acl'])
        self._run_restore_case(
            role_grants={'lang_role': {'SET': True, 'MEMBER': True, 'USAGE': True}},
            **lang_acl_base,
        )

        # Builtin non-extension language non-NULL ACL with delegated grantor refuses on acl even when SET+USAGE hold.
        lang_delegated = _eval_restore_sql(
            'a',
            role_grants={'lang_role': {'SET': True, 'USAGE': True}, 'broker': {'SET': True, 'USAGE': True}},
            schemas=[(2200, 'public', 'control')],
            relations=relations,
            languages=[(13632, 'plpgsql', 'lang_role', [{'grantor': 'broker', 'grantee': 'third'}])],
        )[0]
        self.assertTrue(lang_delegated['owners'])
        self.assertFalse(lang_delegated['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'lang_role': {'SET': True, 'USAGE': True}, 'broker': {'SET': True, 'USAGE': True}},
                schemas=[(2200, 'public', 'control')],
                relations=relations,
                languages=[(13632, 'plpgsql', 'lang_role', [{'grantor': 'broker', 'grantee': 'third'}])],
            )

    def test_dl125_foreign_table_requires_server_usage_on_extension_server(self):
        # Codex R12 P1: a non-extension foreign table (relkind='f') must follow
        # pg_foreign_table.ftserver and require effective USAGE on that server for
        # current_user, even when the referenced server is extension-owned.
        self.assertIn('pg_catalog.pg_foreign_table', pg.RESTORE)
        self.assertIn('has_server_privilege(current_user, ft.ftserver, \'USAGE\')', pg.RESTORE)

        ext_srv_case = dict(
            role_grants={'postgres_super': {'SET': False, 'USAGE': False},
                         'srv_role': {'SET': True, 'USAGE': False}},
            schemas=[(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'control')],
            relations=[(101, 2200, 'ft', 'f', 'control')],
            fdws=[(16402, 'postgres_fdw', 'postgres_super', None)],
            foreign_servers=[(16430, 'ext_srv', 'postgres_super', None, 16402)],
            foreign_tables=[(101, 16430)],
            depends=[('pg_foreign_data_wrapper', 16402, 'e'),
                     ('pg_foreign_server', 16430, 'e')],
            fdw_usage=(),
        )

        # Negative: exact Codex R12 P1 reproduction (control lacks server USAGE).
        no_srv_usage = dict(ext_srv_case, server_usage=())
        bad_row = _eval_restore_sql('a', **no_srv_usage)[0]
        self.assertFalse(bad_row['owners'])
        self.assertTrue(bad_row['acl'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(**no_srv_usage)

        # Positive: varying ONLY control server USAGE passes on the same extension server.
        with_srv_usage = dict(ext_srv_case, server_usage=(('control', 16430),))
        good_row = _eval_restore_sql('a', **with_srv_usage)[0]
        self.assertTrue(good_row['owners'])
        self.assertTrue(good_row['acl'])
        self._run_restore_case(**with_srv_usage)

        # Missing pg_foreign_table mapping fails closed; extension-owned foreign table stays exempt.
        missing_ft = dict(ext_srv_case, foreign_tables=(), server_usage=(('control', 16430),))
        self.assertFalse(_eval_restore_sql('a', **missing_ft)[0]['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(**missing_ft)

        ext_ft = dict(
            ext_srv_case,
            depends=ext_srv_case['depends'] + [('pg_class', 101, 'e')],
            server_usage=(),
        )
        self.assertTrue(_eval_restore_sql('a', **ext_ft)[0]['owners'])
        self._run_restore_case(**ext_ft)

        # Non-extension server: control needs server USAGE even with SET=True, USAGE=False on srvowner.
        user_srv_base = dict(
            role_grants={'srv_role': {'SET': True, 'USAGE': False}},
            schemas=[(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'control')],
            relations=[(101, 2200, 'ft', 'f', 'control')],
            fdws=[(16402, 'postgres_fdw', 'postgres_super', None)],
            foreign_servers=[(401, 'srv_ext', 'srv_role', None, 16402)],
            foreign_tables=[(101, 401)],
            depends=[('pg_foreign_data_wrapper', 16402, 'e')],
            fdw_usage=(('control', 16402), ('srv_role', 16402)),
        )
        self.assertFalse(_eval_restore_sql('a', **dict(user_srv_base, server_usage=()))[0]['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(**dict(user_srv_base, server_usage=()))
        self._run_restore_case(**dict(user_srv_base, server_usage=(('control', 401),)))

    def test_dl125_sequences_inventory_parity(self):
        # Codex R12 P2: SEQUENCES must match admin ACL_SQL kind='S' (schema, name) rows
        # before accepting sequence privilege booleans, while retaining genuinely empty DBs.
        values = dict(self.values, **{'deployment.mode': 'megaui',
                      'database.external_megaui_url': 'postgres://web:dummy@pg.invalid/site',
                      'database.external_migrator_url': 'postgres://migrate:dummy@pg.invalid/site',
                      'database.external_db_init_admin_url': 'postgres://init:dummy@pg.invalid/postgres',
                      'database.external_object_owner_role': 'owner'})
        managed = ['app', 'viewer', 'web']
        roles = managed + ['control', 'reader', 'migrate', 'init', 'owner']
        databases = ['a', 'site', 'views']

        def run_inventory(acl_rows, seq_rows):
            seq_calls = []
            tables = [
                dict(oid=101 + idx, nspoid=2200, schema=row['schema'], name=row['relname'],
                     kind=row.get('kind') or 'r', populated=True,
                     selectable=True, rls=False, force=False, bypass=False, owner=False)
                for idx, row in enumerate(acl_rows)
                if row.get('relname') and row.get('kind') in (None, 'r', 'p', 'm')
            ]

            norm_acls = [_dl85_acl(r) for r in acl_rows]
            role_rows = [_dl85_role(r, login=(r != 'owner'), connlimit=-1) for r in roles]
            member_rows = ([_dl85_member('control', r, admin=True, inherit=False) for r in managed]
                           + [_dl85_member('migrate', 'owner', admin=False, inherit=True, set_option=True)])
            db_rows = [_dl85_db(d, direct=roles if d in databases else []) for d in databases + ['postgres']]

            def transport(command, payload, env):
                db = env['PGDATABASE']
                if '__dl85_batch__' in payload:
                    doc = {}
                    if 'pg_roles' in payload:
                        doc['roles'] = role_rows
                    if 'pg_auth_members' in payload:
                        doc['members'] = member_rows
                    if 'pg_database' in payload:
                        doc['dbs'] = db_rows
                    if 'pg_namespace' in payload and 'relacl' in payload:
                        doc['acl'] = norm_acls
                    if 'pg_default_acl' in payload:
                        doc['default_acl'] = (
                            [{'role': r, 'schema': 'public', 'objtype': objt, 'acl': [f'web={bits}/{r}']}
                             for r in ('migrate', 'owner') for objt, bits in (('r', 'arwd'), ('S', 'rU'))]
                            if db == 'site' else []
                        )
                    return json.dumps(doc)
                if 'has_usage' in payload and 'has_create' in payload:
                    in_part = payload.split('r.oid IN (', 1)[1].split(')', 1)[0]
                    oid_to_role = {_dl85_role(r)['oid']: r for r in roles}
                    return json.dumps([
                        {'role': oid_to_role[int(tok.strip())], 'has_usage': True, 'has_create': True}
                        for tok in in_part.split(',') if tok.strip()
                    ])
                if pg.LOCK_DO in payload:
                    schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                    return '\n'.join(json.dumps(x) for x in (schemas, tables, schemas, tables))
                if pg.RESTORE in payload:
                    return json.dumps([dict(
                        create_db=True, owners=True, acl=True, no_large_objects=True, acls=norm_acls,
                        default_acls=(
                            [{'role': r, 'schema': 'public', 'objtype': objt, 'acl': [f'web={bits}/{r}']}
                             for r in ('migrate', 'owner') for objt, bits in (('r', 'arwd'), ('S', 'rU'))]
                            if db == 'site' else []
                        ),
                    )])
                queries = {
                    'SELECT current_database()': [{'current_database': db}],
                    sm.ROLE_SQL: role_rows,
                    sm.MEMBER_SQL: member_rows,
                    sm.DB_SQL: db_rows,
                    sm.ACL_SQL: norm_acls,
                    sm.CREATE_SQL: [{'allowed': True}],
                    sm.DB_CREATE_SQL: [{'allowed': True}],
                    sm.DEFAULT_ACL_SQL: (
                        [{'role': r, 'schema': 'public', 'objtype': objt, 'acl': [f'web={bits}/{r}']}
                         for r in ('migrate', 'owner') for objt, bits in (('r', 'arwd'), ('S', 'rU'))]
                        if db == 'site' else []
                    ),
                    pg.SEQUENCES: seq_rows,
                    pg.SERVER_VERSION: [{'server_version_num': 160000}],
                    "pg_prepared_xacts WHERE database = ANY(ARRAY['a','site','views']::name[])": [],
                }
                match, = [q for q in queries if q in payload]
                if match == pg.SEQUENCES:
                    seq_calls.append(db)
                return json.dumps(queries[match])

            with patch.object(sm, 'quiet', side_effect=transport):
                try:
                    return sm.verify_external(values)
                except sm.Refusal as exc:
                    exc._seq_calls = list(seq_calls)
                    raise

        table_only_acl = [dict(schema='public', nspacl=None, relname='t', relacl=None, owner='owner', kind='r',
                               nspoid=2200, reloid=101)]
        with_seq_acl = table_only_acl + [
            dict(schema='public', nspacl=None, relname='s', relacl=None, owner='owner', kind='S',
                 nspoid=2200, reloid=102),
        ]
        null_relname_omitted_kind_acl = [
            dict(schema='public', nspacl=None, relname=None, relacl=None, owner=None),
        ]
        table_omitted_kind_acl = [
            dict(schema='public', nspacl=None, relname='t', relacl=None, owner='owner'),
        ]

        # Genuinely empty sequences pass when ACL_SQL has no kind='S' rows.
        self.assertEqual(run_inventory(table_only_acl, [])['managed_dbs'], databases)
        self.assertEqual(run_inventory(null_relname_omitted_kind_acl, [])['managed_dbs'], databases)

        # Matching kind='S' (schema, name) with both USAGE and SELECT passes.
        self.assertEqual(
            run_inventory(with_seq_acl, [dict(schema='public', name='s', usage=True, selectable=True)])['managed_dbs'],
            databases,
        )

        # Missing, renamed, identity-stripped, incomplete-shape, or unexpected sequences fail closed.
        for label, acl_rows, seq_rows in (
            ('missing_sequence', with_seq_acl, []),
            ('renamed_sequence', with_seq_acl, [dict(schema='public', name='s_other', usage=True, selectable=True)]),
            ('wrong_schema', with_seq_acl, [dict(schema='other', name='s', usage=True, selectable=True)]),
            ('stripped_identity', with_seq_acl, [dict(usage=True, selectable=True)]),
            ('extra_sequence', table_only_acl, [dict(schema='public', name='s_extra', usage=True, selectable=True)]),
            ('incomplete_null_relname_omitted_kind', null_relname_omitted_kind_acl, [dict(usage=True, selectable=True)]),
            ('incomplete_table_omitted_kind', table_omitted_kind_acl, [dict(usage=True, selectable=True)]),
            ('incomplete_omitted_kind_extra_sequence', null_relname_omitted_kind_acl,
             [dict(schema='public', name='s_extra', usage=True, selectable=True)]),
        ):
            with self.subTest(case=label):
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$') as caught:
                    run_inventory(acl_rows, seq_rows)
                self.assertEqual(caught.exception._seq_calls, ['a'])

    def test_dl125_sequence_acl_race_between_restore_and_sequences_refused(self):
        # Codex R17 P1: broker (WITH GRANT OPTION) commits GRANT SELECT ON SEQUENCE public.s TO recipient
        # between RESTORE and SEQUENCES; DB_SQL dependent roles and SEQUENCES booleans remain unchanged,
        # yet the post-export ACL_SQL + RESTORE re-check must catch the delegated grant and refuse.
        values = {
            'deployment.mode': 'storage-only',
            'database.external_admin_url': 'postgres://control:dummy@pg.invalid/postgres',
            'database.external_export_url': 'postgres://reader:dummy@pg.invalid/postgres',
            'database.external_mega2_url': 'postgres://app:dummy@pg.invalid/a',
        }
        roles = ['app', 'control', 'reader', 'broker', 'recipient']

        def run_race(*, race_between_restore_and_sequences=False, hide_acl_drift=False, call_at=1,
                     revoke_bit_before_second_restore=None, corrupt_acls=False):
            state = {'delegated_granted': False, 'seq_calls': 0, 'restore_calls': 0}

            def read(url, db, sql, params=()):
                if sql == 'SELECT current_database()':
                    return [{'current_database': db}]
                if sql == sm.ROLE_SQL:
                    return [_dl85_role(r, connlimit=-1) for r in roles]
                if sql == sm.MEMBER_SQL:
                    return [_dl85_member('control', 'app', admin=True, inherit=False)]
                if sql == sm.DB_SQL:
                    return [
                        _dl85_db('postgres'),
                        _dl85_db('a', direct=['control', 'reader', 'app'],
                                 grantees=['control', 'reader', 'app', 'broker', 'recipient'],
                                 dependencies=['control', 'reader', 'app', 'broker', 'recipient']),
                    ]
                if sql == sm.ACL_SQL:
                    seq_acl = ['reader=Ur/control', 'broker=r*/control']
                    if state['delegated_granted'] and not hide_acl_drift:
                        seq_acl.append('recipient=r/broker')
                    return [
                        _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 't',
                                   'relacl': ['recipient=r/control'], 'owner': 'control', 'kind': 'r',
                                   'nspoid': 2200, 'reloid': 101}),
                        _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 's',
                                   'relacl': seq_acl, 'owner': 'control', 'kind': 'S',
                                   'nspoid': 2200, 'reloid': 102}),
                    ]
                if sql == sm.CREATE_SQL:
                    return [{'allowed': True}]
                if sql == sm.DEFAULT_ACL_SQL:
                    return []
                if sql == pg.SERVER_VERSION:
                    return [{'server_version_num': 160000}]
                if isinstance(sql, (list, tuple)):
                    schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                    tables = [dict(oid=101, nspoid=2200, schema='public', name='t', kind='r', populated=True,
                                   selectable=True, rls=False, force=False, bypass=False, owner=False)]
                    return [schemas, tables, schemas, tables]
                if sql == pg.RESTORE:
                    state['restore_calls'] += 1
                    reader_privs = ('USAGE', 'SELECT')
                    if state['restore_calls'] == 2 and revoke_bit_before_second_restore == 'SELECT':
                        reader_privs = ('USAGE',)
                    elif state['restore_calls'] == 2 and revoke_bit_before_second_restore == 'USAGE':
                        reader_privs = ('SELECT',)
                    seq_acl = [
                        {'grantee': 'reader', 'grantor': 'control', 'privs': reader_privs},
                        {'grantee': 'broker', 'grantor': 'control', 'privs': ('SELECT',), 'grant_option': True},
                    ]
                    if state['delegated_granted']:
                        seq_acl.append({'grantee': 'recipient', 'grantor': 'broker', 'privs': ('SELECT',)})
                    res = _eval_restore_sql(
                        db,
                        role_grants={'app': {'USAGE': False, 'SET': True, 'MEMBER': True},
                                     'broker': {'USAGE': True, 'SET': True, 'MEMBER': True},
                                     'recipient': {'USAGE': True, 'SET': True, 'MEMBER': True}},
                        schemas=[(2200, 'public', 'control')],
                        relations=[
                            (101, 2200, 't', 'r', 'control', [{'grantee': 'recipient', 'grantor': 'control'}]),
                            (102, 2200, 's', 'S', 'control', seq_acl),
                        ],
                    )
                    if hide_acl_drift:
                        res[0]['acls'] = [
                            _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 't',
                                       'relacl': ['recipient=r/control'], 'owner': 'control', 'kind': 'r',
                                       'nspoid': 2200, 'reloid': 101}),
                            _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 's',
                                       'relacl': ['reader=Ur/control', 'broker=r*/control'], 'owner': 'control', 'kind': 'S',
                                       'nspoid': 2200, 'reloid': 102}),
                        ]
                    if corrupt_acls:
                        res[0]['acls'] = None
                    return res
                if sql == pg.SEQUENCES:
                    state['seq_calls'] += 1
                    if race_between_restore_and_sequences and state['seq_calls'] == call_at:
                        state['delegated_granted'] = True
                    return [{'schema': 'public', 'name': 's', 'usage': True, 'selectable': True}]
                if sql == pg.PREPARED:
                    return []
                raise AssertionError(sql)

            with patch.object(sm, 'pg_read', side_effect=read):
                return sm.verify_external(values)

        self.assertEqual(run_race(race_between_restore_and_sequences=False)['managed_dbs'], ['a'])
        for call_at in (1, 2):
            with self.subTest(call_at=call_at):
                with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
                    run_race(race_between_restore_and_sequences=True, hide_acl_drift=False, call_at=call_at)
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    run_race(race_between_restore_and_sequences=True, hide_acl_drift=True, call_at=call_at)

        # Codex R21 P1: revoking either SELECT or USAGE bit from reader immediately before the 2nd
        # RESTORE call leaves SEQUENCES and reader membership unchanged, yet single-statement
        # RESTORE.acls catches the drift and raises EXTERNAL_PG_CATALOG_CHANGED.
        for revoked_bit in ('SELECT', 'USAGE'):
            with self.subTest(revoked_bit=revoked_bit), \
                    self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
                run_race(revoke_bit_before_second_restore=revoked_bit)
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_race(corrupt_acls=True)

    def test_dl125_sequence_inherited_membership_revoked_after_first_sequences_refused(self):
        # Codex R18 P1: control owns public.s and grants USAGE, SELECT to broker alone; reader
        # inherits via membership in broker. Immediately after the first SEQUENCES read returns
        # true, another session commits REVOKE broker FROM reader (leaving ACL_SQL, DB_SQL,
        # RESTORE, and PREPARED unchanged). Both MEMBER_SQL re-check and final SEQUENCES re-run
        # must catch the lost sequence privilege and refuse before returning the fence plan.
        values = {
            'deployment.mode': 'storage-only',
            'database.external_admin_url': 'postgres://control:dummy@pg.invalid/postgres',
            'database.external_export_url': 'postgres://reader:dummy@pg.invalid/postgres',
            'database.external_mega2_url': 'postgres://app:dummy@pg.invalid/a',
        }
        roles = ['app', 'control', 'reader', 'broker']

        def run_revocation(*, revoke_after_first_sequences, hide_member_drift=False):
            state = {'revoked': False}

            def read(url, db, sql, params=()):
                if sql == 'SELECT current_database()':
                    return [{'current_database': db}]
                if sql == sm.ROLE_SQL:
                    return [_dl85_role(r, connlimit=-1) for r in roles]
                if sql == sm.MEMBER_SQL:
                    members = [_dl85_member('control', 'app', admin=True, inherit=False)]
                    if not (state['revoked'] and not hide_member_drift):
                        members.append(_dl85_member('reader', 'broker', admin=False, inherit=True))
                    return members
                if sql == sm.DB_SQL:
                    return [
                        _dl85_db('postgres'),
                        _dl85_db('a', direct=['control', 'reader', 'app'],
                                 grantees=['control', 'reader', 'app', 'broker'],
                                 dependencies=['control', 'reader', 'app', 'broker']),
                    ]
                if sql == sm.ACL_SQL:
                    return [
                        _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 't',
                                   'relacl': ['reader=r/control'], 'owner': 'control', 'kind': 'r',
                                   'nspoid': 2200, 'reloid': 101}),
                        _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 's',
                                   'relacl': ['broker=Ur/control'], 'owner': 'control', 'kind': 'S',
                                   'nspoid': 2200, 'reloid': 102}),
                    ]
                if sql == sm.CREATE_SQL:
                    return [{'allowed': True}]
                if sql == sm.DEFAULT_ACL_SQL:
                    return []
                if sql == pg.SERVER_VERSION:
                    return [{'server_version_num': 160000}]
                if isinstance(sql, (list, tuple)):
                    schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                    tables = [dict(oid=101, nspoid=2200, schema='public', name='t', kind='r', populated=True,
                                   selectable=True, rls=False, force=False, bypass=False, owner=False)]
                    return [schemas, tables, schemas, tables]
                if sql == pg.RESTORE:
                    return _eval_restore_sql(
                        db,
                        role_grants={'app': {'USAGE': False, 'SET': True, 'MEMBER': True},
                                     'broker': {'USAGE': True, 'SET': True, 'MEMBER': True}},
                        schemas=[(2200, 'public', 'control')],
                        relations=[
                            (101, 2200, 't', 'r', 'control', [{'grantee': 'reader', 'grantor': 'control', 'privs': ('SELECT',)}]),
                            (102, 2200, 's', 'S', 'control', [{'grantee': 'broker', 'grantor': 'control', 'privs': ('USAGE', 'SELECT')}]),
                        ],
                    )
                if sql == pg.SEQUENCES:
                    self.assertIn('//reader:', url)
                    has_access = not state['revoked']
                    if revoke_after_first_sequences and not state['revoked']:
                        state['revoked'] = True
                    return [{'schema': 'public', 'name': 's', 'usage': has_access, 'selectable': has_access}]
                if sql == pg.PREPARED:
                    return []
                raise AssertionError(sql)

            with patch.object(sm, 'pg_read', side_effect=read):
                return sm.verify_external(values)

        self.assertEqual(run_revocation(revoke_after_first_sequences=False)['managed_dbs'], ['a'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_revocation(revoke_after_first_sequences=True, hide_member_drift=False)
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            run_revocation(revoke_after_first_sequences=True, hide_member_drift=True)

        # Also verify MEMBER_SQL drift alone (when SEQUENCES stays true) refuses EXTERNAL_PG_CATALOG_CHANGED.
        def run_member_drift_only():
            state = {'seq_calls': 0}

            def read(url, db, sql, params=()):
                if sql == 'SELECT current_database()':
                    return [{'current_database': db}]
                if sql == sm.ROLE_SQL:
                    return [_dl85_role(r, connlimit=-1) for r in roles]
                if sql == sm.MEMBER_SQL:
                    members = [_dl85_member('control', 'app', admin=True, inherit=False)]
                    if state['seq_calls'] == 0:
                        members.append(_dl85_member('reader', 'broker', admin=False, inherit=True))
                    return members
                if sql == sm.DB_SQL:
                    return [
                        _dl85_db('postgres'),
                        _dl85_db('a', direct=['control', 'reader', 'app'],
                                 grantees=['control', 'reader', 'app', 'broker'],
                                 dependencies=['control', 'reader', 'app', 'broker']),
                    ]
                if sql == sm.ACL_SQL:
                    return [
                        _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 't',
                                   'relacl': None, 'owner': 'control', 'kind': 'r',
                                   'nspoid': 2200, 'reloid': 101}),
                        _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 's',
                                   'relacl': None, 'owner': 'control', 'kind': 'S',
                                   'nspoid': 2200, 'reloid': 102}),
                    ]
                if sql == sm.CREATE_SQL:
                    return [{'allowed': True}]
                if sql == sm.DEFAULT_ACL_SQL:
                    return []
                if sql == pg.SERVER_VERSION:
                    return [{'server_version_num': 160000}]
                if isinstance(sql, (list, tuple)):
                    schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                    tables = [dict(oid=101, nspoid=2200, schema='public', name='t', kind='r', populated=True,
                                   selectable=True, rls=False, force=False, bypass=False, owner=False)]
                    return [schemas, tables, schemas, tables]
                if sql == pg.RESTORE:
                    return [dict(
                        create_db=True, owners=True, acl=True, no_large_objects=True,
                        acls=[
                            _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 't',
                                       'relacl': None, 'owner': 'control', 'kind': 'r',
                                       'nspoid': 2200, 'reloid': 101}),
                            _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 's',
                                       'relacl': None, 'owner': 'control', 'kind': 'S',
                                       'nspoid': 2200, 'reloid': 102}),
                        ],
                        default_acls=[],
                    )]
                if sql == pg.SEQUENCES:
                    state['seq_calls'] += 1
                    return [{'schema': 'public', 'name': 's', 'usage': True, 'selectable': True}]
                if sql == pg.PREPARED:
                    return []
                raise AssertionError(sql)

            with patch.object(sm, 'pg_read', side_effect=read):
                return sm.verify_external(values)

        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            run_member_drift_only()

    def test_dl125_superuser_types_untrusted_languages_and_ts_am_refused(self):
        # Claude R17 P2-2: standalone base/shell types (typtype in ('b','p')), routines in
        # untrusted or un-USAGEable languages, non-extension pg_ts_parser/pg_ts_template, and
        # non-extension pg_am (oid >= 16384) must fail RESTORE.owners, while extensions pass.
        schemas = [(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'control')]
        relations = [(101, 2200, 't', 'r', 'control')]

        for bad_typtype in ('b', 'p'):
            with self.subTest(typtype=bad_typtype):
                bad_type = [(301, 2200, 'custom_raw', 0, 0, 'control', None, bad_typtype)]
                row = _eval_restore_sql('a', role_grants={}, schemas=schemas, relations=relations, types=bad_type)[0]
                self.assertFalse(row['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(role_grants={}, schemas=schemas, relations=relations, types=bad_type)

        # Extension-owned base type (deptype='e') and array companion remain accepted.
        self._run_restore_case(
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas,
            relations=relations,
            types=[
                (301, 2200, 'ext_base', 0, 302, 'postgres_super', None, 'b'),
                (302, 2200, '_ext_base', 0, 0, 'postgres_super', None, 'b'),
            ],
            depends=[('pg_type', 301, 'e')],
        )

        # Untrusted language routine or trusted language without USAGE refuses; extension C routine passes.
        untrusted_lang = [(16410, 'plpython3u', 'postgres_super', None, False)]
        untrusted_proc = [(201, 2200, 'unsafe_fn', 'control', None, 16410)]
        row_untrusted = _eval_restore_sql(
            'a', role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas, relations=relations, languages=untrusted_lang, routines=untrusted_proc,
            depends=[('pg_language', 16410, 'e')],
        )[0]
        self.assertFalse(row_untrusted['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
                schemas=schemas, relations=relations, languages=untrusted_lang, routines=untrusted_proc,
                depends=[('pg_language', 16410, 'e')],
            )

        self._run_restore_case(
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas, relations=relations, languages=untrusted_lang, routines=untrusted_proc,
            depends=[('pg_language', 16410, 'e'), ('pg_proc', 201, 'e')],
        )

        trusted_lang = [(16411, 'pl_trusted', 'control', None, True)]
        trusted_proc = [(202, 2200, 'safe_fn', 'control', None, 16411)]
        row_no_lang_usage = _eval_restore_sql(
            'a', role_grants={}, schemas=schemas, relations=relations,
            languages=trusted_lang, routines=trusted_proc,
            depends=[('pg_language', 16411, 'e')], language_usage=(),
        )[0]
        self.assertFalse(row_no_lang_usage['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={}, schemas=schemas, relations=relations,
                languages=trusted_lang, routines=trusted_proc,
                depends=[('pg_language', 16411, 'e')], language_usage=(),
            )
        self._run_restore_case(
            role_grants={}, schemas=schemas, relations=relations,
            languages=trusted_lang, routines=trusted_proc,
            depends=[('pg_language', 16411, 'e')], language_usage=(('control', 16411),),
        )

        # Claude P2-1 (R54): standalone non-extension pg_language (oid >= 16384) requires superuser
        # outside an extension, so even control-owned standalone languages must refuse RESTORE.owners,
        # while builtin languages (oid < 16384) and extension-owned languages (deptype='e') pass.
        row_standalone_lang = _eval_restore_sql(
            'a', role_grants={}, schemas=schemas, relations=relations,
            languages=[(16412, 'pl_custom', 'control', None, True)],
        )[0]
        self.assertFalse(row_standalone_lang['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={}, schemas=schemas, relations=relations,
                languages=[(16412, 'pl_custom', 'control', None, True)],
            )
        self._run_restore_case(
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas, relations=relations,
            languages=[(13632, 'plpgsql', 'postgres_super', None, True),
                       (16412, 'pl_ext', 'postgres_super', None, True)],
            depends=[('pg_language', 16412, 'e')],
        )

        # Non-extension pg_ts_parser, pg_ts_template (non-system schema), and pg_am (oid >= 16384) refuse.
        for label, extra in (
            ('ts_parser', dict(ts_parsers=[(16420, 2200, 'prs1')])),
            ('ts_template', dict(ts_templates=[(16421, 2200, 'tmpl1')])),
            ('access_method', dict(access_methods=[(16422, 'custom_am')])),
        ):
            with self.subTest(superuser_catalog=label):
                row = _eval_restore_sql('a', role_grants={}, schemas=schemas, relations=relations, **extra)[0]
                self.assertFalse(row['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(role_grants={}, schemas=schemas, relations=relations, **extra)

        # Built-in pg_catalog parsers/templates, built-in pg_am (oid < 16384), and deptype='e' rows pass.
        self._run_restore_case(
            role_grants={},
            schemas=schemas,
            relations=relations,
            ts_parsers=[(3722, 11, 'default'), (16420, 2200, 'ext_prs')],
            ts_templates=[(3727, 11, 'simple'), (16421, 2200, 'ext_tmpl')],
            access_methods=[(403, 'btree'), (2742, 'gin'), (16422, 'ext_am')],
            depends=[('pg_ts_parser', 16420, 'e'), ('pg_ts_template', 16421, 'e'), ('pg_am', 16422, 'e')],
        )

        # Claude R18 P2-1: CREATE TYPE ... AS RANGE auto-creates internal LANGUAGE internal constructors
        # (deptype='i', proowner=bootstrap superuser) which pg_dump recreates via CREATE TYPE, so they
        # must pass; standalone non-internal LANGUAGE internal routines remain refused.
        internal_lang = [(12, 'internal', 'postgres_super', None, False)]
        range_type = [(310, 2200, 'int_range', 0, 311, 'control', None, 'r')]
        range_ctor = [(205, 2200, 'int_range', 'postgres_super', None, 12)]
        row_range_ok = _eval_restore_sql(
            'a',
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas,
            relations=relations,
            languages=internal_lang,
            types=range_type,
            routines=range_ctor,
            depends=[('pg_proc', 205, 'i')],
        )[0]
        self.assertTrue(row_range_ok['owners'])
        self._run_restore_case(
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas,
            relations=relations,
            languages=internal_lang,
            types=range_type,
            routines=range_ctor,
            depends=[('pg_proc', 205, 'i')],
        )

        standalone_internal = [(206, 2200, 'standalone_internal', 'control', None, 12)]
        row_internal_bad = _eval_restore_sql(
            'a',
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas,
            relations=relations,
            languages=internal_lang,
            routines=standalone_internal,
        )[0]
        self.assertFalse(row_internal_bad['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
                schemas=schemas,
                relations=relations,
                languages=internal_lang,
                routines=standalone_internal,
            )

        # Claude R19 P2-1: user-defined aggregate (prokind='a', prolang='internal') skips the
        # untrusted-language check while still enforcing owner/schema checks; prokind='f' refuses.
        agg_internal = [(207, 2200, 'my_sum', 'control', None, 12, 'a')]
        row_agg_ok = _eval_restore_sql(
            'a',
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas,
            relations=relations,
            languages=internal_lang,
            routines=agg_internal,
        )[0]
        self.assertTrue(row_agg_ok['owners'])
        self._run_restore_case(
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas,
            relations=relations,
            languages=internal_lang,
            routines=agg_internal,
        )

        # Claude R19 P2-3: indexes (relkind in ('i','I')) on extension tables do not carry direct
        # deptype='e' dependencies and follow their parent table owner without false refusal.
        ext_table_with_idx = relations + [
            (150, 2200, 'ext_tbl', 'r', 'postgres_super', None),
            (151, 2200, 'ext_tbl_pkey', 'i', 'postgres_super', None),
            (152, 2200, 'ext_part_idx', 'I', 'postgres_super', None),
        ]
        row_idx_ok = _eval_restore_sql(
            'a',
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas,
            relations=ext_table_with_idx,
            indexes=[(151, 150), (152, 150)],
            depends=[('pg_class', 150, 'e')],
        )[0]
        self.assertTrue(row_idx_ok['owners'])
        self._run_restore_case(
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas,
            relations=ext_table_with_idx,
            indexes=[(151, 150), (152, 150)],
            depends=[('pg_class', 150, 'e')],
        )

        # Claude R21 P2-1: extension-owned composite types record deptype='e' on pg_type (c.reltype),
        # not on the backing pg_class row (relkind='c'), so they must pass owners while user-owned
        # composite types without deptype='e' still enforce owner SET + schema checks.
        ext_comp_rel = relations + [(150, 2200, 'crosstab_2', 'c', 'postgres_super', None)]
        ext_comp_type = [(151, 2200, 'crosstab_2', 150, 0, 'postgres_super', None, 'c')]
        row_ext_comp = _eval_restore_sql(
            'a',
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas,
            relations=ext_comp_rel,
            types=ext_comp_type,
            depends=[('pg_type', 151, 'e')],
        )[0]
        self.assertTrue(row_ext_comp['owners'])
        self._run_restore_case(
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas,
            relations=ext_comp_rel,
            types=ext_comp_type,
            depends=[('pg_type', 151, 'e')],
        )
        row_user_comp_bad = _eval_restore_sql(
            'a',
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas,
            relations=ext_comp_rel,
            types=ext_comp_type,
        )[0]
        self.assertFalse(row_user_comp_bad['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
                schemas=schemas,
                relations=ext_comp_rel,
                types=ext_comp_type,
            )

    def test_dl125_role_membership_admin_loss_between_role_check_and_export_refused(self):
        # Codex R19 P1: control -> app loses ADMIN OPTION between _role_precheck (MEMBER_SQL calls 1-2)
        # and pg_precheck.precheck (MEMBER_SQL calls 3-4), while ACL_SQL, DB_SQL, RESTORE, SEQUENCES,
        # and PREPARED otherwise pass. Precheck must compare against the validated role-check snapshot
        # and refuse EXTERNAL_PG_CATALOG_CHANGED.
        values = {
            'deployment.mode': 'storage-only',
            'database.external_admin_url': 'postgres://control:dummy@pg.invalid/postgres',
            'database.external_export_url': 'postgres://reader:dummy@pg.invalid/postgres',
            'database.external_mega2_url': 'postgres://app:dummy@pg.invalid/a',
        }
        roles = ['app', 'control', 'reader']

        def run_admin_loss(*, drop_admin_after_role_check):
            state = {'member_calls': 0}

            def read(url, db, sql, params=()):
                if sql == 'SELECT current_database()':
                    return [{'current_database': db}]
                if sql == sm.ROLE_SQL:
                    return [_dl85_role(r, connlimit=-1) for r in roles]
                if sql == sm.MEMBER_SQL:
                    state['member_calls'] += 1
                    has_admin = not (drop_admin_after_role_check and state['member_calls'] >= 3)
                    return [_dl85_member('control', 'app', admin=has_admin, inherit=False)]
                if sql == sm.DB_SQL:
                    return [
                        _dl85_db('postgres'),
                        _dl85_db('a', direct=['control', 'reader', 'app'],
                                 grantees=['control', 'reader', 'app'],
                                 dependencies=['control', 'reader', 'app']),
                    ]
                if sql == sm.ACL_SQL:
                    return [
                        _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 't',
                                   'relacl': None, 'owner': 'control', 'kind': 'r',
                                   'nspoid': 2200, 'reloid': 101}),
                        _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 's',
                                   'relacl': None, 'owner': 'control', 'kind': 'S',
                                   'nspoid': 2200, 'reloid': 102}),
                    ]
                if sql == sm.CREATE_SQL:
                    return [{'allowed': True}]
                if sql == sm.DEFAULT_ACL_SQL:
                    return []
                if sql == pg.SERVER_VERSION:
                    return [{'server_version_num': 160000}]
                if isinstance(sql, (list, tuple)):
                    schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                    tables = [dict(oid=101, nspoid=2200, schema='public', name='t', kind='r', populated=True,
                                   selectable=True, rls=False, force=False, bypass=False, owner=False)]
                    return [schemas, tables, schemas, tables]
                if sql == pg.RESTORE:
                    return [dict(
                        create_db=True, owners=True, acl=True, no_large_objects=True,
                        acls=[
                            _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 't',
                                       'relacl': None, 'owner': 'control', 'kind': 'r',
                                       'nspoid': 2200, 'reloid': 101}),
                            _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 's',
                                       'relacl': None, 'owner': 'control', 'kind': 'S',
                                       'nspoid': 2200, 'reloid': 102}),
                        ],
                        default_acls=[],
                    )]
                if sql == pg.SEQUENCES:
                    return [{'schema': 'public', 'name': 's', 'usage': True, 'selectable': True}]
                if sql == pg.PREPARED:
                    return []
                raise AssertionError(sql)

            with patch.object(sm, 'pg_read', side_effect=read):
                return sm.verify_external(values)

        self.assertEqual(run_admin_loss(drop_admin_after_role_check=False)['managed_dbs'], ['a'])
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            run_admin_loss(drop_admin_after_role_check=True)

    def test_dl125_pre_probe_member_drift_refused_before_probes_even_if_reverted(self):
        # Claude R58 P2-4: pin the pre-probe pg_auth_members re-compare (before probes)
        # separately from the post-probe re-compare by reverting drift on call 4 and
        # asserting EXTERNAL_PG_CATALOG_CHANGED fires with zero per-DB probe calls.
        values = {
            'deployment.mode': 'storage-only',
            'database.external_admin_url': 'postgres://control:dummy@pg.invalid/postgres',
            'database.external_export_url': 'postgres://reader:dummy@pg.invalid/postgres',
            'database.external_mega2_url': 'postgres://app:dummy@pg.invalid/a',
        }
        roles = ['app', 'control', 'reader']
        state = {'member_calls': 0, 'probe_calls': []}

        def read(url, db, sql, params=()):
            if sql == 'SELECT current_database()':
                return [{'current_database': db}]
            if sql == sm.ROLE_SQL:
                return [_dl85_role(r, connlimit=-1) for r in roles]
            if sql == sm.MEMBER_SQL:
                state['member_calls'] += 1
                # Calls 1-2: _role_precheck baseline (admin=True).
                # Call 3: pre-probe check in pg_precheck.precheck (transient drift admin=False).
                # Call 4: post-probe check (reverted to admin=True).
                has_admin = state['member_calls'] != 3
                return [_dl85_member('control', 'app', admin=has_admin, inherit=False)]
            if sql == sm.DB_SQL:
                return [
                    _dl85_db('postgres'),
                    _dl85_db('a', direct=['control', 'reader', 'app'],
                             grantees=['control', 'reader', 'app'],
                             dependencies=['control', 'reader', 'app']),
                ]
            if sql == sm.ACL_SQL:
                return [
                    _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 't',
                               'relacl': None, 'owner': 'control', 'kind': 'r',
                               'nspoid': 2200, 'reloid': 101}),
                    _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 's',
                               'relacl': None, 'owner': 'control', 'kind': 'S',
                               'nspoid': 2200, 'reloid': 102}),
                ]
            if sql == sm.CREATE_SQL:
                return [{'allowed': True}]
            if sql == sm.DEFAULT_ACL_SQL:
                return []
            if sql == pg.PREPARED:
                return []
            if sql in (pg.SERVER_VERSION, pg.RESTORE, pg.SEQUENCES) or isinstance(sql, (list, tuple)):
                state['probe_calls'].append((db, type(sql).__name__))
                if sql == pg.SERVER_VERSION:
                    return [{'server_version_num': 160000}]
                if isinstance(sql, (list, tuple)):
                    schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                    tables = [dict(oid=101, nspoid=2200, schema='public', name='t', kind='r', populated=True,
                                   selectable=True, rls=False, force=False, bypass=False, owner=False)]
                    return [schemas, tables, schemas, tables]
                if sql == pg.RESTORE:
                    return [dict(
                        create_db=True, owners=True, acl=True, no_large_objects=True,
                        acls=[
                            _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 't',
                                       'relacl': None, 'owner': 'control', 'kind': 'r',
                                       'nspoid': 2200, 'reloid': 101}),
                            _dl85_acl({'schema': 'public', 'nspacl': None, 'relname': 's',
                                       'relacl': None, 'owner': 'control', 'kind': 'S',
                                       'nspoid': 2200, 'reloid': 102}),
                        ],
                        default_acls=[],
                    )]
                return [{'schema': 'public', 'name': 's', 'usage': True, 'selectable': True}]
            raise AssertionError(sql)

        with patch.object(sm, 'pg_read', side_effect=read):
            with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
                sm.verify_external(values)
        self.assertEqual(state['member_calls'], 3)
        self.assertEqual(state['probe_calls'], [])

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

    def test_dl125_malformed_server_version_num_refused(self):
        # Claude R55 P2-2: _server_version_num rejects non-integer, non-positive, and wrong-shape rows
        self.assertEqual(pg._server_version_num(lambda u, d, s: [{'server_version_num': 160000}], 'postgres://control:pw@pg.invalid/postgres'), 160000)
        self.assertEqual(pg._server_version_num(lambda u, d, s: [{'server_version_num': 150000}], 'postgres://control:pw@pg.invalid/postgres'), 150000)
        for bad_rows in (
            [{'server_version_num': '160000'}],
            [{'server_version_num': True}],
            [{'server_version_num': 0}],
            [{'server_version_num': -1}],
            [{'server_version_num': []}],
            [{'server_version_num': None}],
            [{'server_version_num': 160000}, {'server_version_num': 160000}],
            [],
            [{}],
            [160000],
            '160000',
        ):
            with self.subTest(bad_rows=bad_rows):
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    pg._server_version_num(lambda u, d, s, _r=bad_rows: _r, 'postgres://control:pw@pg.invalid/postgres')
                def bad_read(url, db, sql, params=(), _r=bad_rows):
                    if sql == pg.SERVER_VERSION:
                        return _r
                    return self.read(url, db, sql, params)
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    pg.precheck(self.values, 'storage-only', bad_read)

    def test_dl125_r57_relation_index_and_statistics_ext_require_usage(self):
        # Codex R56 P1 + Claude R56 P2-1:
        # 1. Exact Codex R56 P1 repro (table + index + extended statistics on SET-only app role) refuses.
        repro_row = _eval_restore_sql(
            'a',
            server_version_num='160000',
            role_grants={'app': {'SET': True, 'USAGE': False}},
            schemas=[(2200, 'public', 'control')],
            schema_create={('app', 2200, 'CREATE')},
            relations=[
                (101, 2200, 't', 'r', 'app', None),
                (102, 2200, 't_x', 'i', 'app', None),
            ],
            indexes=[(102, 101)],
            statistics_ext=[(103, 2200, 's', 'app', 101)],
        )[0]
        self.assertFalse(repro_row['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                server_version_num='160000',
                role_grants={'app': {'SET': True, 'USAGE': False}},
                schemas=[(2200, 'public', 'control')],
                schema_create={('app', 2200, 'CREATE')},
                relations=[
                    (101, 2200, 't', 'r', 'app', None),
                    (102, 2200, 't_x', 'i', 'app', None),
                ],
                indexes=[(102, 101)],
                statistics_ext=[(103, 2200, 's', 'app', 101)],
            )

        # 2. All non-extension relkinds in ('r', 'p', 'm', 'S') refuse SET-only / MEMBER-only
        #    (USAGE=False) and pass when inherited USAGE=True holds.
        schemas = [(2200, 'public', 'control')]
        for ver, deny_grants, allow_grants in (
            ('160000', {'app': {'SET': True, 'USAGE': False}}, {'app': {'SET': True, 'USAGE': True}}),
            ('150000', {'app': {'MEMBER': True, 'USAGE': False}}, {'app': {'MEMBER': True, 'USAGE': True}}),
        ):
            for kind in ('r', 'p', 'm', 'S'):
                with self.subTest(ver=ver, kind=kind):
                    bad = _eval_restore_sql(
                        'a', server_version_num=ver, role_grants=deny_grants, schemas=schemas,
                        schema_create={('app', 2200, 'CREATE')},
                        relations=[(101, 2200, 'obj_' + kind, kind, 'app', None)],
                    )[0]
                    self.assertFalse(bad['owners'])
                    with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                        self._run_restore_case(
                            server_version_num=ver, role_grants=deny_grants, schemas=schemas,
                            schema_create={('app', 2200, 'CREATE')},
                            relations=[(101, 2200, 'obj_' + kind, kind, 'app', None)],
                        )
                    good = _eval_restore_sql(
                        'a', server_version_num=ver, role_grants=allow_grants, schemas=schemas,
                        schema_create={('app', 2200, 'CREATE')},
                        relations=[(101, 2200, 'obj_' + kind, kind, 'app', None)],
                    )[0]
                    self.assertTrue(good['owners'])
                    self._run_restore_case(
                        server_version_num=ver, role_grants=allow_grants, schemas=schemas,
                        schema_create={('app', 2200, 'CREATE')},
                        relations=[(101, 2200, 'obj_' + kind, kind, 'app', None)],
                    )

        # 3. Positive inherited-owner (USAGE=True) passes for table + index + statistics_ext on PG16+ & PG15.
        for ver, allow_grants in (
            ('160000', {'app': {'SET': True, 'USAGE': True}}),
            ('150000', {'app': {'MEMBER': True, 'USAGE': True}}),
        ):
            with self.subTest(positive_combo_ver=ver):
                ok = _eval_restore_sql(
                    'a', server_version_num=ver, role_grants=allow_grants, schemas=schemas,
                    schema_create={('app', 2200, 'CREATE')},
                    relations=[(101, 2200, 't', 'r', 'app', None), (102, 2200, 't_x', 'i', 'app', None)],
                    indexes=[(102, 101)],
                    statistics_ext=[(103, 2200, 's', 'app', 101)],
                )[0]
                self.assertTrue(ok['owners'])
                self._run_restore_case(
                    server_version_num=ver, role_grants=allow_grants, schemas=schemas,
                    schema_create={('app', 2200, 'CREATE')},
                    relations=[(101, 2200, 't', 'r', 'app', None), (102, 2200, 't_x', 'i', 'app', None)],
                    indexes=[(102, 101)],
                    statistics_ext=[(103, 2200, 's', 'app', 101)],
                )

        # 4. Independent pg_index.indrelid and pg_statistic_ext.stxrelid checks (with extension exemptions):
        #    - Non-extension statistics_ext on an extension table (postgres_super, USAGE=False) refuses
        #      even when stxowner='control'.
        #    - Extension-member statistics_ext (deptype='e') and extension-table index pass.
        ext_base = [
            (101, 2200, 't', 'r', 'control', None),
            (150, 2200, 'ext_tbl', 'r', 'postgres_super', None),
            (151, 2200, 'ext_tbl_idx', 'i', 'postgres_super', None),
        ]
        user_stx_on_ext = _eval_restore_sql(
            'a',
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas,
            relations=ext_base,
            indexes=[(151, 150)],
            statistics_ext=[(154, 2200, 'user_stx', 'control', 150)],
            depends=[('pg_class', 150, 'e')],
        )[0]
        self.assertFalse(user_stx_on_ext['owners'])
        with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
            self._run_restore_case(
                role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
                schemas=schemas,
                relations=ext_base,
                indexes=[(151, 150)],
                statistics_ext=[(154, 2200, 'user_stx', 'control', 150)],
                depends=[('pg_class', 150, 'e')],
            )

        ext_stx_and_idx_ok = _eval_restore_sql(
            'a',
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas,
            relations=ext_base,
            indexes=[(151, 150)],
            statistics_ext=[(153, 2200, 'ext_stx', 'postgres_super', 150)],
            depends=[('pg_class', 150, 'e'), ('pg_statistic_ext', 153, 'e')],
        )[0]
        self.assertTrue(ext_stx_and_idx_ok['owners'])
        self._run_restore_case(
            role_grants={'postgres_super': {'SET': False, 'USAGE': False}},
            schemas=schemas,
            relations=ext_base,
            indexes=[(151, 150)],
            statistics_ext=[(153, 2200, 'ext_stx', 'postgres_super', 150)],
            depends=[('pg_class', 150, 'e'), ('pg_statistic_ext', 153, 'e')],
        )

        # Unparented/missing indrelid target in pg_index fails closed even when index relkind='i' owner is control.
        dangling_idx = _eval_restore_sql(
            'a',
            role_grants={},
            schemas=schemas,
            relations=[(101, 2200, 't', 'r', 'control'), (102, 2200, 't_x', 'i', 'control')],
            indexes=[(102, 999)],
        )[0]
        self.assertFalse(dangling_idx['owners'])

    def test_dl125_view_with_non_select_rule_requires_owner_usage(self):
        # Codex R57 P1-1: non-extension view with replayable non-SELECT rule requires effective
        # USAGE on its owner (without column ACLs masking), while plain views without rules pass SET-only.
        schemas = [(2200, 'public', 'control')]
        relations = [(101, 2200, 'v', 'v', 'app', None)]
        rules = [(101, 'discard_insert', '3')]

        for ver, deny_grants, allow_grants in (
            ('160000', {'app': {'SET': True, 'USAGE': False}}, {'app': {'SET': True, 'USAGE': True}}),
            ('150000', {'app': {'MEMBER': True, 'USAGE': False}}, {'app': {'MEMBER': True, 'USAGE': True}}),
        ):
            with self.subTest(ver=ver):
                # 1) Plain view with only implicit SELECT rule passes SET=True, USAGE=False.
                plain_ok = _eval_restore_sql(
                    'a', server_version_num=ver, role_grants=deny_grants, schemas=schemas,
                    schema_create={('app', 2200, 'CREATE')},
                    relations=relations, rules=(),
                )[0]
                self.assertTrue(plain_ok['owners'])
                self.assertTrue(plain_ok['acl'])

                # 2) View with non-SELECT rule fails SET=True, USAGE=False (NULL relacl and no columns).
                bad = _eval_restore_sql(
                    'a', server_version_num=ver, role_grants=deny_grants, schemas=schemas,
                    schema_create={('app', 2200, 'CREATE')},
                    relations=relations, rules=rules,
                )[0]
                self.assertFalse(bad['owners'])
                self.assertTrue(bad['acl'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        server_version_num=ver, role_grants=deny_grants, schemas=schemas,
                        schema_create={('app', 2200, 'CREATE')},
                        relations=relations, rules=rules,
                    )

                # 3) View with non-SELECT rule passes when inherited USAGE=True also holds.
                good = _eval_restore_sql(
                    'a', server_version_num=ver, role_grants=allow_grants, schemas=schemas,
                    schema_create={('app', 2200, 'CREATE')},
                    relations=relations, rules=rules,
                )[0]
                self.assertTrue(good['owners'])
                self.assertTrue(good['acl'])
                self._run_restore_case(
                    server_version_num=ver, role_grants=allow_grants, schemas=schemas,
                    schema_create={('app', 2200, 'CREATE')},
                    relations=relations, rules=rules,
                )

    def test_dl125_view_with_non_internal_trigger_requires_owner_usage(self):
        # Codex R58 P1: non-extension view with only implicit _RETURN rule plus a replayable
        # non-internal pg_trigger (e.g. INSTEAD OF INSERT) requires effective USAGE on its
        # owner, while plain views, internal triggers, and extension triggers pass SET-only.
        self.assertIn('pg_catalog.pg_trigger', pg.RESTORE)
        self.assertIn('pg_catalog.pg_trigger', pg.RESTORE_PG14)
        schemas = [(2200, 'public', 'control')]
        relations = [(101, 2200, 'v', 'v', 'app', None)]
        base_rule = [(101, '_RETURN', '1')]
        instead_trigger = [(16501, 101, False)]

        for ver, deny_grants, allow_grants in (
            ('160000', {'app': {'SET': True, 'USAGE': False}}, {'app': {'SET': True, 'USAGE': True}}),
            ('150000', {'app': {'MEMBER': True, 'USAGE': False}}, {'app': {'MEMBER': True, 'USAGE': True}}),
        ):
            with self.subTest(ver=ver):
                # 1) Plain view control (only _RETURN, no non-internal trigger) passes SET-only.
                plain_ok = _eval_restore_sql(
                    'a', server_version_num=ver, role_grants=deny_grants, schemas=schemas,
                    schema_create={('app', 2200, 'CREATE')},
                    relations=relations, rules=base_rule, triggers=(),
                )[0]
                self.assertTrue(plain_ok['owners'])
                self.assertTrue(plain_ok['acl'])
                self._run_restore_case(
                    server_version_num=ver, role_grants=deny_grants, schemas=schemas,
                    schema_create={('app', 2200, 'CREATE')},
                    relations=relations, rules=base_rule, triggers=(),
                )

                # 2) Negative: _RETURN + non-internal INSTEAD OF INSERT trigger refuses USAGE=False.
                bad = _eval_restore_sql(
                    'a', server_version_num=ver, role_grants=deny_grants, schemas=schemas,
                    schema_create={('app', 2200, 'CREATE')},
                    relations=relations, rules=base_rule, triggers=instead_trigger,
                )[0]
                self.assertFalse(bad['owners'])
                self.assertTrue(bad['acl'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        server_version_num=ver, role_grants=deny_grants, schemas=schemas,
                        schema_create={('app', 2200, 'CREATE')},
                        relations=relations, rules=base_rule, triggers=instead_trigger,
                    )

                # 3) Positive inherited-owner (USAGE=True) passes with the same INSTEAD OF trigger.
                good = _eval_restore_sql(
                    'a', server_version_num=ver, role_grants=allow_grants, schemas=schemas,
                    schema_create={('app', 2200, 'CREATE')},
                    relations=relations, rules=base_rule, triggers=instead_trigger,
                )[0]
                self.assertTrue(good['owners'])
                self.assertTrue(good['acl'])
                self._run_restore_case(
                    server_version_num=ver, role_grants=allow_grants, schemas=schemas,
                    schema_create={('app', 2200, 'CREATE')},
                    relations=relations, rules=base_rule, triggers=instead_trigger,
                )

                # 4) Internal (tgisinternal=True) and extension-owned (deptype='e') triggers pass.
                for trig_label, trig_kwargs in (
                    ('internal', dict(triggers=[(16502, 101, True)])),
                    ('extension', dict(triggers=[(16503, 101, False)], depends=[('pg_trigger', 16503, 'e')])),
                ):
                    with self.subTest(ver=ver, exempt_trigger=trig_label):
                        exempt_row = _eval_restore_sql(
                            'a', server_version_num=ver, role_grants=deny_grants, schemas=schemas,
                            schema_create={('app', 2200, 'CREATE')},
                            relations=relations, rules=base_rule, **trig_kwargs,
                        )[0]
                        self.assertTrue(exempt_row['owners'])
                        self.assertTrue(exempt_row['acl'])
                        self._run_restore_case(
                            server_version_num=ver, role_grants=deny_grants, schemas=schemas,
                            schema_create={('app', 2200, 'CREATE')},
                            relations=relations, rules=base_rule, **trig_kwargs,
                        )

    def test_dl125_foreign_table_with_non_internal_trigger_requires_owner_usage(self):
        # Codex R59 P1: non-extension foreign table (relkind='f') with a replayable
        # non-internal pg_trigger requires effective USAGE on its owner, while plain
        # foreign tables, internal triggers, and extension triggers pass SET/MEMBER-only.
        self.assertIn("c.relkind IN ('v', 'f')", pg.RESTORE)
        self.assertIn("c.relkind IN ('v', 'f')", pg.RESTORE_PG14)
        schemas = [(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'control')]
        relations = [(101, 2200, 'ft', 'f', 'app', None)]
        fdws = [(16402, 'postgres_fdw', 'postgres_super', None)]
        foreign_servers = [(16430, 'ext_srv', 'postgres_super', None, 16402)]
        foreign_tables = [(101, 16430)]
        base_depends = [('pg_foreign_data_wrapper', 16402, 'e'), ('pg_foreign_server', 16430, 'e')]
        ft_trigger = [(16501, 101, False)]

        for ver, deny_grants, allow_grants in (
            ('160000',
             {'postgres_super': {'SET': False, 'USAGE': False}, 'app': {'SET': True, 'USAGE': False}},
             {'postgres_super': {'SET': False, 'USAGE': False}, 'app': {'SET': True, 'USAGE': True}}),
            ('150000',
             {'postgres_super': {'MEMBER': False, 'USAGE': False}, 'app': {'MEMBER': True, 'USAGE': False}},
             {'postgres_super': {'MEMBER': False, 'USAGE': False}, 'app': {'MEMBER': True, 'USAGE': True}}),
        ):
            base_case = dict(
                server_version_num=ver,
                schemas=schemas,
                schema_create={('app', 2200, 'CREATE')},
                relations=relations,
                fdws=fdws,
                foreign_servers=foreign_servers,
                foreign_tables=foreign_tables,
                fdw_usage=(),
                server_usage=(('control', 16430),),
            )
            with self.subTest(ver=ver):
                # 1) Plain foreign table control (no triggers) passes SET/MEMBER-only.
                plain_ok = _eval_restore_sql(
                    'a', role_grants=deny_grants, depends=base_depends, triggers=(), **base_case
                )[0]
                self.assertTrue(plain_ok['owners'])
                self.assertTrue(plain_ok['acl'])
                self._run_restore_case(
                    role_grants=deny_grants, depends=base_depends, triggers=(), **base_case
                )

                # 2) Negative: foreign table + non-internal pg_trigger refuses USAGE=False.
                bad = _eval_restore_sql(
                    'a', role_grants=deny_grants, depends=base_depends, triggers=ft_trigger, **base_case
                )[0]
                self.assertFalse(bad['owners'])
                self.assertTrue(bad['acl'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        role_grants=deny_grants, depends=base_depends, triggers=ft_trigger, **base_case
                    )

                # 3) Positive inherited-owner (USAGE=True) passes with the same trigger.
                good = _eval_restore_sql(
                    'a', role_grants=allow_grants, depends=base_depends, triggers=ft_trigger, **base_case
                )[0]
                self.assertTrue(good['owners'])
                self.assertTrue(good['acl'])
                self._run_restore_case(
                    role_grants=allow_grants, depends=base_depends, triggers=ft_trigger, **base_case
                )

                # 4) Internal (tgisinternal=True) and extension-owned (deptype='e') triggers pass.
                for trig_label, trig_list, extra_deps in (
                    ('internal', [(16502, 101, True)], []),
                    ('extension', [(16503, 101, False)], [('pg_trigger', 16503, 'e')]),
                ):
                    with self.subTest(ver=ver, exempt_trigger=trig_label):
                        exempt_row = _eval_restore_sql(
                            'a',
                            role_grants=deny_grants,
                            depends=base_depends + extra_deps,
                            triggers=trig_list,
                            **base_case,
                        )[0]
                        self.assertTrue(exempt_row['owners'])
                        self.assertTrue(exempt_row['acl'])
                        self._run_restore_case(
                            role_grants=deny_grants,
                            depends=base_depends + extra_deps,
                            triggers=trig_list,
                            **base_case,
                        )

    def test_dl125_default_acl_revoked_after_role_check_refuses_catalog_changed(self):
        # Codex R57 P2-1: persistent default ACL revocation after both role_precheck samples
        # must be caught by RESTORE.default_acls comparison against orig_default_acl -> EXTERNAL_PG_CATALOG_CHANGED.
        values = {
            'deployment.mode': 'megaui',
            'database.external_admin_url': 'postgres://control:dummy@pg.invalid/postgres',
            'database.external_export_url': 'postgres://reader:dummy@pg.invalid/postgres',
            'database.external_mega2_url': 'postgres://app:dummy@pg.invalid/a',
            'database.external_megaui_url': 'postgres://web:dummy@pg.invalid/site',
            'database.external_migrator_url': 'postgres://migrate:dummy@pg.invalid/site',
            'database.external_db_init_admin_url': 'postgres://init:dummy@pg.invalid/postgres',
            'database.external_prebuilt': False,
        }
        roles = ['app', 'web', 'control', 'reader', 'migrate', 'init']

        def run_case(revoke_at_restore_call=None):
            state = {'restore_calls': 0}
            init_site_defaults = [
                {'role': 'migrate', 'schema': 'public', 'objtype': 'r', 'acl': ['web=arwd/migrate']},
                {'role': 'migrate', 'schema': 'public', 'objtype': 'S', 'acl': ['web=rU/migrate']},
            ]
            revoked_site_defaults = [
                {'role': 'migrate', 'schema': 'public', 'objtype': 'r', 'acl': ['web=arwd/migrate']},
            ]

            def read(url, db, sql, params=()):
                if sql == 'SELECT current_database()':
                    return [{'current_database': db}]
                if sql == sm.ROLE_SQL:
                    return [_dl85_role(r, connlimit=-1) for r in roles]
                if sql == sm.MEMBER_SQL:
                    return (
                        [_dl85_member('control', p, admin=True, inherit=False) for p in ('app', 'web')]
                        + [_dl85_member('control', 'migrate', admin=False, inherit=True, set_option=True)]
                    )
                if sql == sm.DB_SQL:
                    return [
                        _dl85_db('postgres'),
                        _dl85_db('a', direct=['control', 'reader', 'migrate', 'init', 'app', 'web']),
                        _dl85_db('site', direct=['control', 'reader', 'migrate', 'init', 'app', 'web']),
                    ]
                if sql == sm.ACL_SQL:
                    return [_dl85_acl({
                        'schema': 'public', 'nspacl': ['app=UC/control', 'web=UC/control', 'migrate=UC/control'],
                        'relname': None, 'relacl': None, 'owner': None,
                    })]
                if sql == sm.DEFAULT_ACL_SQL:
                    return copy.deepcopy(init_site_defaults) if db == 'site' else []
                if sql == sm.CREATE_SQL:
                    return [{'allowed': True}]
                if sql == sm.DB_CREATE_SQL:
                    return [{'allowed': True}]
                if 'has_usage' in sql and 'has_create' in sql:
                    oid_to_role = {_dl85_role(r)['oid']: r for r in roles}
                    in_part = sql.split('r.oid IN (', 1)[1].split(')', 1)[0]
                    return [{'role': oid_to_role[int(tok.strip())], 'has_usage': True, 'has_create': True}
                            for tok in in_part.split(',') if tok.strip()]
                if sql == pg.SERVER_VERSION:
                    return [{'server_version_num': 160000}]
                if isinstance(sql, (list, tuple)):
                    schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
                    return [schemas, [], schemas, []]
                if sql == pg.RESTORE:
                    if db == 'site':
                        state['restore_calls'] += 1
                    cur_defaults = (
                        revoked_site_defaults
                        if (db == 'site' and revoke_at_restore_call is not None
                            and state['restore_calls'] >= revoke_at_restore_call)
                        else (init_site_defaults if db == 'site' else [])
                    )
                    return [dict(
                        create_db=True, owners=True, acl=True, no_large_objects=True,
                        acls=[_dl85_acl({
                            'schema': 'public', 'nspacl': ['app=UC/control', 'web=UC/control', 'migrate=UC/control'],
                            'relname': None, 'relacl': None, 'owner': None,
                        })],
                        default_acls=copy.deepcopy(cur_defaults),
                    )]
                if sql == pg.SEQUENCES:
                    return []
                if sql == pg.PREPARED:
                    return []
                raise AssertionError(sql)

            with patch.object(sm, 'pg_read', side_effect=read):
                return sm.verify_external(values)

        self.assertEqual(run_case(revoke_at_restore_call=None)['managed_dbs'], ['a', 'site'])
        for call_n in (1, 2):
            with self.subTest(revoke_at_restore_call=call_n):
                with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
                    run_case(revoke_at_restore_call=call_n)

    def test_dl125_commented_view_and_objects_require_owner_usage(self):
        # Codex R60 P1: post-ownership-transfer COMMENT / SECURITY LABEL / ALTER ... SET DEFAULT
        # statements execute as current_user during non-superuser pg_restore, so objects with
        # pg_description / pg_seclabel / pg_shdescription / pg_shseclabel / pg_attrdef require
        # effective USAGE on the object owner while plain uncommented/unlabeled objects pass SET/MEMBER.
        for cat_tbl in ('pg_description', 'pg_seclabel', 'pg_shdescription', 'pg_shseclabel', 'pg_attrdef'):
            self.assertIn(f'pg_catalog.{cat_tbl}', pg.RESTORE)
            self.assertIn(f'pg_catalog.{cat_tbl}', pg.RESTORE_PG14)

        base_schemas = [(2200, 'public', 'control')]
        view_rel = [(101, 2200, 'v', 'v', 'app', None)]
        base_rule = [(101, '_RETURN', '1')]
        ft_rel = [(102, 2200, 'ft', 'f', 'app', None)]
        ft_kwargs = dict(
            schemas=[(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'control')],
            relations=ft_rel,
            fdws=[(16402, 'postgres_fdw', 'postgres_super', None)],
            foreign_servers=[(16430, 'ext_srv', 'postgres_super', None, 16402)],
            foreign_tables=[(102, 16430)],
            depends=[('pg_foreign_data_wrapper', 16402, 'e'), ('pg_foreign_server', 16430, 'e')],
            fdw_usage=(),
            server_usage=(('control', 16430),),
        )

        def assert_case(ver, role_grants, expect_allow, **kwargs):
            row = _eval_restore_sql('a', server_version_num=ver, role_grants=role_grants, **kwargs)[0]
            self.assertTrue(row['acl'])
            if expect_allow:
                self.assertTrue(row['owners'])
                self._run_restore_case(server_version_num=ver, role_grants=role_grants, **kwargs)
            else:
                self.assertFalse(row['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(server_version_num=ver, role_grants=role_grants, **kwargs)

        for ver, deny_app, allow_app in (
            ('160000',
             {'postgres_super': {'SET': False, 'USAGE': False}, 'app': {'SET': True, 'USAGE': False}},
             {'postgres_super': {'SET': False, 'USAGE': False}, 'app': {'SET': True, 'USAGE': True}}),
            ('150000',
             {'postgres_super': {'MEMBER': False, 'USAGE': False}, 'app': {'MEMBER': True, 'USAGE': False}},
             {'postgres_super': {'MEMBER': False, 'USAGE': False}, 'app': {'MEMBER': True, 'USAGE': True}}),
        ):
            view_base = dict(schemas=base_schemas, schema_create={('app', 2200, 'CREATE')},
                             relations=view_rel, rules=base_rule)
            with self.subTest(ver=ver):
                # 1) Plain uncommented/unlabeled view control passes SET/MEMBER-only.
                assert_case(ver, deny_app, True, **view_base)

                # 2) View comment (objsubid=0), view column comment (objsubid=1),
                #    view pg_attrdef column default, and view pg_seclabel require USAGE.
                for label, extra in (
                    ('view_comment', dict(descriptions=[(101, 'pg_class', 0, 'view doc')])),
                    ('view_col_comment', dict(descriptions=[(101, 'pg_class', 1, 'col doc')])),
                    ('view_attrdef', dict(attrdefs=[(16601, 101, 1, '0')])),
                    ('view_seclabel', dict(seclabels=[(101, 'pg_class', 0, 'selinux', 'lbl')])),
                ):
                    with self.subTest(ver=ver, case=label):
                        assert_case(ver, deny_app, False, **view_base, **extra)
                        assert_case(ver, allow_app, True, **view_base, **extra)

                # 3) Foreign table (relkind='f'): plain passes SET/MEMBER; comment or attrdef requires USAGE.
                ft_case = dict(ft_kwargs, schema_create={('app', 2200, 'CREATE')})
                with self.subTest(ver=ver, case='foreign_table_plain'):
                    assert_case(ver, deny_app, True, **ft_case)
                for label, extra in (
                    ('foreign_table_comment', dict(descriptions=[(102, 'pg_class', 0, 'ft doc')])),
                    ('foreign_table_attrdef', dict(attrdefs=[(16602, 102, 1, 'now()')])),
                ):
                    with self.subTest(ver=ver, case=label):
                        assert_case(ver, deny_app, False, **ft_case, **extra)
                        assert_case(ver, allow_app, True, **ft_case, **extra)

                # 4) Function (pg_proc): plain passes SET/MEMBER; commented or seclabeled requires USAGE.
                fn_case = dict(schemas=base_schemas, schema_create={('app', 2200, 'CREATE')},
                               relations=(), routines=[(201, 2200, 'fn', 'app')])
                with self.subTest(ver=ver, case='proc_plain'):
                    assert_case(ver, deny_app, True, **fn_case)
                for label, extra in (
                    ('proc_comment', dict(descriptions=[(201, 'pg_proc', 0, 'fn doc')])),
                    ('proc_seclabel', dict(seclabels=[(201, 'pg_proc', 0, 'selinux', 'fn_lbl')])),
                ):
                    with self.subTest(ver=ver, case=label):
                        assert_case(ver, deny_app, False, **fn_case, **extra)
                        assert_case(ver, allow_app, True, **fn_case, **extra)

                # 5) Schema (pg_namespace): plain passes SET/MEMBER; commented or seclabeled requires USAGE.
                ns_case = dict(schemas=[(2200, 'public', 'control'), (2201, 'app_ns', 'app')], relations=())
                with self.subTest(ver=ver, case='schema_plain'):
                    assert_case(ver, deny_app, True, **ns_case)
                for label, extra in (
                    ('schema_comment', dict(descriptions=[(2201, 'pg_namespace', 0, 'ns doc')])),
                    ('schema_seclabel', dict(seclabels=[(2201, 'pg_namespace', 0, 'selinux', 'ns_lbl')])),
                ):
                    with self.subTest(ver=ver, case=label):
                        assert_case(ver, deny_app, False, **ns_case, **extra)
                        assert_case(ver, allow_app, True, **ns_case, **extra)

                # 6) Database (pg_database): plain passes SET/MEMBER; pg_shdescription / pg_shseclabel requires USAGE.
                db_case = dict(db_owner='app', schemas=base_schemas, relations=())
                with self.subTest(ver=ver, case='db_plain'):
                    assert_case(ver, deny_app, True, **db_case)
                with self.subTest(ver=ver, case='db_shdescription'):
                    assert_case(ver, deny_app, False, **db_case,
                                shdescriptions=[(16384, 'pg_database', 'db doc')])
                    assert_case(ver, allow_app, True, **db_case,
                                shdescriptions=[(16384, 'pg_database', 'db doc')])
                with self.subTest(ver=ver, case='db_shseclabel'):
                    assert_case(ver, deny_app, False, **db_case,
                                shseclabels=[(16384, 'pg_database', 'selinux', 'db_lbl')])
                    assert_case(ver, allow_app, True, **db_case,
                                shseclabels=[(16384, 'pg_database', 'selinux', 'db_lbl')])

    def test_dl125_composite_type_rule_and_constraint_metadata_require_owner_usage(self):
        # Codex R61 P1: composite type COMMENT/SECURITY LABEL ON TYPE attaches to pg_type (c.reltype),
        # _RETURN rule metadata attaches to pg_rewrite (rw.oid), and foreign-table / domain
        # constraint metadata attaches to pg_constraint (con.oid).
        for cat_tbl in ('pg_type', 'pg_rewrite', 'pg_constraint'):
            self.assertIn(f'pg_catalog.{cat_tbl}', pg.RESTORE)
            self.assertIn(f'pg_catalog.{cat_tbl}', pg.RESTORE_PG14)

        base_schemas = [(2200, 'public', 'control')]
        ft_kwargs = dict(
            schemas=[(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'control')],
            schema_create={('app', 2200, 'CREATE')},
            relations=[(102, 2200, 'ft', 'f', 'app', None)],
            fdws=[(16402, 'postgres_fdw', 'postgres_super', None)],
            foreign_servers=[(16430, 'ext_srv', 'postgres_super', None, 16402)],
            foreign_tables=[(102, 16430)],
            depends=[('pg_foreign_data_wrapper', 16402, 'e'), ('pg_foreign_server', 16430, 'e')],
            fdw_usage=(),
            server_usage=(('control', 16430),),
        )

        def assert_case(ver, role_grants, expect_allow, **kwargs):
            row = _eval_restore_sql('a', server_version_num=ver, role_grants=role_grants, **kwargs)[0]
            self.assertTrue(row['acl'])
            if expect_allow:
                self.assertTrue(row['owners'])
                self._run_restore_case(server_version_num=ver, role_grants=role_grants, **kwargs)
            else:
                self.assertFalse(row['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(server_version_num=ver, role_grants=role_grants, **kwargs)

        for ver, deny_app, allow_app in (
            ('160000',
             {'postgres_super': {'SET': False, 'USAGE': False}, 'app': {'SET': True, 'USAGE': False}},
             {'postgres_super': {'SET': False, 'USAGE': False}, 'app': {'SET': True, 'USAGE': True}}),
            ('150000',
             {'postgres_super': {'MEMBER': False, 'USAGE': False}, 'app': {'MEMBER': True, 'USAGE': False}},
             {'postgres_super': {'MEMBER': False, 'USAGE': False}, 'app': {'MEMBER': True, 'USAGE': True}}),
        ):
            with self.subTest(ver=ver):
                # 1) Standalone composite type (relkind='c'): plain passes SET/MEMBER-only;
                #    COMMENT ON TYPE / SECURITY LABEL ON TYPE (pg_type via c.reltype) or column
                #    comment (pg_class) requires USAGE on owner.
                comp_base = dict(
                    schemas=base_schemas,
                    schema_create={('app', 2200, 'CREATE')},
                    relations=[(101, 2200, 'pair', 'c', 'app', None, 301)],
                    types=[(301, 2200, 'pair', 101, 302, 'app', None, 'c')],
                )
                assert_case(ver, deny_app, True, **comp_base)
                for label, extra in (
                    ('comp_type_comment', dict(descriptions=[(301, 'pg_type', 0, 'pair doc')])),
                    ('comp_type_seclabel', dict(seclabels=[(301, 'pg_type', 0, 'selinux', 'pair_lbl')])),
                    ('comp_col_comment', dict(descriptions=[(101, 'pg_class', 1, 'attr doc')])),
                ):
                    with self.subTest(ver=ver, case=label):
                        assert_case(ver, deny_app, False, **comp_base, **extra)
                        assert_case(ver, allow_app, True, **comp_base, **extra)

                # Extension-owned composite type remains exempt even with pg_type/pg_class metadata.
                ext_comp = dict(
                    schemas=base_schemas,
                    relations=[(150, 2200, 'ext_pair', 'c', 'postgres_super', None, 350)],
                    types=[(350, 2200, 'ext_pair', 150, 0, 'postgres_super', None, 'c')],
                    depends=[('pg_type', 350, 'e')],
                    descriptions=[(350, 'pg_type', 0, 'ext doc')],
                    seclabels=[(350, 'pg_type', 0, 'selinux', 'ext_lbl')],
                )
                assert_case(
                    ver,
                    {'postgres_super': {'SET' if ver == '160000' else 'MEMBER': False, 'USAGE': False}},
                    True,
                    **ext_comp,
                )

                # 2) View _RETURN rule metadata (pg_rewrite): plain _RETURN passes SET/MEMBER-only;
                #    comment or security label on _RETURN rule requires USAGE.
                view_rule_base = dict(
                    schemas=base_schemas,
                    schema_create={('app', 2200, 'CREATE')},
                    relations=[(101, 2200, 'v', 'v', 'app', None)],
                    rules=[(19101, 101, '_RETURN', '1')],
                )
                assert_case(ver, deny_app, True, **view_rule_base)
                for label, extra in (
                    ('return_rule_comment', dict(descriptions=[(19101, 'pg_rewrite', 0, 'rule doc')])),
                    ('return_rule_seclabel', dict(seclabels=[(19101, 'pg_rewrite', 0, 'selinux', 'rule_lbl')])),
                ):
                    with self.subTest(ver=ver, case=label):
                        assert_case(ver, deny_app, False, **view_rule_base, **extra)
                        assert_case(ver, allow_app, True, **view_rule_base, **extra)

                # 3) Foreign table pg_constraint metadata: plain CHECK constraint passes SET/MEMBER;
                #    comment or security label on pg_constraint requires USAGE.
                ft_con_base = dict(ft_kwargs, constraints=[(19201, 102, 0, 'chk_ft')])
                assert_case(ver, deny_app, True, **ft_con_base)
                for label, extra in (
                    ('ft_constraint_comment', dict(descriptions=[(19201, 'pg_constraint', 0, 'con doc')])),
                    ('ft_constraint_seclabel', dict(seclabels=[(19201, 'pg_constraint', 0, 'selinux', 'con_lbl')])),
                ):
                    with self.subTest(ver=ver, case=label):
                        assert_case(ver, deny_app, False, **ft_con_base, **extra)
                        assert_case(ver, allow_app, True, **ft_con_base, **extra)

                # 4) Domain pg_constraint metadata (typrelid=0): plain CHECK constraint passes SET/MEMBER;
                #    comment or security label on pg_constraint requires USAGE.
                dom_con_base = dict(
                    schemas=base_schemas,
                    schema_create={('app', 2200, 'CREATE')},
                    relations=(),
                    types=[(305, 2200, 'pos_int', 0, 0, 'app', None, 'd')],
                    constraints=[(19301, 0, 305, 'chk_pos')],
                )
                assert_case(ver, deny_app, True, **dom_con_base)
                for label, extra in (
                    ('dom_constraint_comment', dict(descriptions=[(19301, 'pg_constraint', 0, 'dom con doc')])),
                    ('dom_constraint_seclabel', dict(seclabels=[(19301, 'pg_constraint', 0, 'selinux', 'dom_lbl')])),
                ):
                    with self.subTest(ver=ver, case=label):
                        assert_case(ver, deny_app, False, **dom_con_base, **extra)
                        assert_case(ver, allow_app, True, **dom_con_base, **extra)

    def test_dl125_unvalidated_domain_and_foreign_table_constraints_require_owner_usage(self):
        # Codex R62 P1: NOT VALID (convalidated = false) constraints on domains and foreign
        # tables are replayed via separate ALTER ... ADD CONSTRAINT ... NOT VALID after
        # ownership transfer, so they require effective owner USAGE even without metadata,
        # whereas inline validated (convalidated = true) constraints retain SET/MEMBER behavior.
        self.assertIn('convalidated', pg.RESTORE)
        self.assertIn('convalidated', pg.RESTORE_PG14)

        base_schemas = [(2200, 'public', 'control')]
        ft_kwargs = dict(
            schemas=[(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'control')],
            schema_create={('app', 2200, 'CREATE')},
            relations=[(102, 2200, 'ft', 'f', 'app', None)],
            fdws=[(16402, 'postgres_fdw', 'postgres_super', None)],
            foreign_servers=[(16430, 'ext_srv', 'postgres_super', None, 16402)],
            foreign_tables=[(102, 16430)],
            depends=[('pg_foreign_data_wrapper', 16402, 'e'), ('pg_foreign_server', 16430, 'e')],
            fdw_usage=(),
            server_usage=(('control', 16430),),
        )
        dom_kwargs = dict(
            schemas=base_schemas,
            schema_create={('app', 2200, 'CREATE')},
            relations=(),
            types=[(305, 2200, 'pos_int', 0, 0, 'app', None, 'd')],
        )

        def assert_case(ver, role_grants, expect_allow, **kwargs):
            row = _eval_restore_sql('a', server_version_num=ver, role_grants=role_grants, **kwargs)[0]
            self.assertTrue(row['acl'])
            if expect_allow:
                self.assertTrue(row['owners'])
                self._run_restore_case(server_version_num=ver, role_grants=role_grants, **kwargs)
            else:
                self.assertFalse(row['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(server_version_num=ver, role_grants=role_grants, **kwargs)

        for ver, deny_app, allow_app in (
            ('160000',
             {'postgres_super': {'SET': False, 'USAGE': False}, 'app': {'SET': True, 'USAGE': False}},
             {'postgres_super': {'SET': False, 'USAGE': False}, 'app': {'SET': True, 'USAGE': True}}),
            ('150000',
             {'postgres_super': {'MEMBER': False, 'USAGE': False}, 'app': {'MEMBER': True, 'USAGE': False}},
             {'postgres_super': {'MEMBER': False, 'USAGE': False}, 'app': {'MEMBER': True, 'USAGE': True}}),
        ):
            with self.subTest(ver=ver):
                # Domain CHECK constraints (no comments or security labels):
                # validated (convalidated=True) passes SET/MEMBER-only;
                # unvalidated (convalidated=False) requires USAGE.
                with self.subTest(ver=ver, case='domain_validated'):
                    assert_case(ver, deny_app, True, **dom_kwargs,
                                constraints=[(19301, 0, 305, 'chk_pos', True)])
                with self.subTest(ver=ver, case='domain_unvalidated'):
                    assert_case(ver, deny_app, False, **dom_kwargs,
                                constraints=[(19301, 0, 305, 'chk_pos', False)])
                    assert_case(ver, allow_app, True, **dom_kwargs,
                                constraints=[(19301, 0, 305, 'chk_pos', False)])

                # Foreign table CHECK constraints (no comments or security labels):
                # validated (convalidated=True) passes SET/MEMBER-only;
                # unvalidated (convalidated=False) requires USAGE.
                with self.subTest(ver=ver, case='ft_validated'):
                    assert_case(ver, deny_app, True, **ft_kwargs,
                                constraints=[(19201, 102, 0, 'chk_ft', True)])
                with self.subTest(ver=ver, case='ft_unvalidated'):
                    assert_case(ver, deny_app, False, **ft_kwargs,
                                constraints=[(19201, 102, 0, 'chk_ft', False)])
                    assert_case(ver, allow_app, True, **ft_kwargs,
                                constraints=[(19201, 102, 0, 'chk_ft', False)])

    def test_dl125_leakproof_routine_refused_unless_extension_member(self):
        # Codex R63 P1-1: non-extension LEAKPROOF routines require superuser during restore
        # even when written in a trusted language (e.g. SQL) and owned by control; ordinary
        # non-leakproof SQL functions with prosupport=0 and extension-owned LEAKPROOF routines pass.
        self.assertIn('proleakproof', pg.RESTORE)
        self.assertIn('proleakproof', pg.RESTORE_PG14)
        schemas = [(2200, 'public', 'control')]

        for ver in ('160000', '150000'):
            with self.subTest(ver=ver):
                ordinary = _eval_restore_sql(
                    'a', server_version_num=ver, role_grants={}, schemas=schemas, relations=(),
                    routines=[(201, 2200, 'dl125_identity', 'control', None, 14, 'f', False, 0)],
                )[0]
                self.assertTrue(ordinary['owners'])
                self._run_restore_case(
                    server_version_num=ver, role_grants={}, schemas=schemas, relations=(),
                    routines=[(201, 2200, 'dl125_identity', 'control', None, 14, 'f', False, 0)],
                )

                leakproof_bad = _eval_restore_sql(
                    'a', server_version_num=ver, role_grants={}, schemas=schemas, relations=(),
                    routines=[(201, 2200, 'dl125_identity', 'control', None, 14, 'f', True, 0)],
                )[0]
                self.assertFalse(leakproof_bad['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        server_version_num=ver, role_grants={}, schemas=schemas, relations=(),
                        routines=[(201, 2200, 'dl125_identity', 'control', None, 14, 'f', True, 0)],
                    )

                ext_leakproof = _eval_restore_sql(
                    'a', server_version_num=ver,
                    role_grants={'postgres_super': {'SET' if ver == '160000' else 'MEMBER': False, 'USAGE': False}},
                    schemas=schemas, relations=(),
                    routines=[(202, 2200, 'ext_leakproof', 'postgres_super', None, 14, 'f', True, 0)],
                    depends=[('pg_proc', 202, 'e')],
                )[0]
                self.assertTrue(ext_leakproof['owners'])
                self._run_restore_case(
                    server_version_num=ver,
                    role_grants={'postgres_super': {'SET' if ver == '160000' else 'MEMBER': False, 'USAGE': False}},
                    schemas=schemas, relations=(),
                    routines=[(202, 2200, 'ext_leakproof', 'postgres_super', None, 14, 'f', True, 0)],
                    depends=[('pg_proc', 202, 'e')],
                )

    def test_dl125_prosupport_routine_refused_unless_extension_member(self):
        # Codex R64 P1-2 & Claude R64 P2-1: non-extension routines declaring a planner SUPPORT
        # function (pg_proc.prosupport::oid <> 0::oid) require superuser during restore even
        # when written in a trusted language and owned by control; cast regproc explicitly to oid.
        for sql in (pg.RESTORE, pg.RESTORE_PG14):
            self.assertIn('COALESCE(p.prosupport::oid, 0::oid) <> 0::oid', sql)
            self.assertNotIn('COALESCE(p.prosupport, 0)', sql)

        schemas = [(2200, 'public', 'control')]
        for ver in ('160000', '150000'):
            with self.subTest(ver=ver):
                ordinary = _eval_restore_sql(
                    'a', server_version_num=ver, role_grants={}, schemas=schemas, relations=(),
                    routines=[(201, 2200, 'dl125_like', 'control', None, 14, 'f', False, 0)],
                )[0]
                self.assertTrue(ordinary['owners'])
                self._run_restore_case(
                    server_version_num=ver, role_grants={}, schemas=schemas, relations=(),
                    routines=[(201, 2200, 'dl125_like', 'control', None, 14, 'f', False, 0)],
                )

                support_bad = _eval_restore_sql(
                    'a', server_version_num=ver, role_grants={}, schemas=schemas, relations=(),
                    routines=[(201, 2200, 'dl125_like', 'control', None, 14, 'f', False, 16399)],
                )[0]
                self.assertFalse(support_bad['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        server_version_num=ver, role_grants={}, schemas=schemas, relations=(),
                        routines=[(201, 2200, 'dl125_like', 'control', None, 14, 'f', False, 16399)],
                    )

                ext_support = _eval_restore_sql(
                    'a', server_version_num=ver,
                    role_grants={'postgres_super': {'SET' if ver == '160000' else 'MEMBER': False, 'USAGE': False}},
                    schemas=schemas, relations=(),
                    routines=[(202, 2200, 'ext_supported', 'postgres_super', None, 14, 'f', False, 16399)],
                    depends=[('pg_proc', 202, 'e')],
                )[0]
                self.assertTrue(ext_support['owners'])
                self._run_restore_case(
                    server_version_num=ver,
                    role_grants={'postgres_super': {'SET' if ver == '160000' else 'MEMBER': False, 'USAGE': False}},
                    schemas=schemas, relations=(),
                    routines=[(202, 2200, 'ext_supported', 'postgres_super', None, 14, 'f', False, 16399)],
                    depends=[('pg_proc', 202, 'e')],
                )

    def test_dl125_user_mapping_requires_server_owner_usage_or_self_privilege(self):
        # Codex R63 P1-2: CREATE USER MAPPING replays as current_user after ALTER SERVER ... OWNER TO.
        # Inspect only pg_catalog.pg_user_mappings existence/identity (never umoptions/credentials):
        # PUBLIC (umuser=0) and third-party mappings require effective s.srvowner USAGE, while self
        # mappings require effective server USAGE or effective s.srvowner USAGE; extension mappings exempt.
        for sql in (pg.RESTORE, pg.RESTORE_PG14):
            self.assertIn('pg_catalog.pg_user_mappings', sql)
            self.assertNotIn('umoptions', sql)

        schemas = [(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'control')]
        fdws = [(16402, 'postgres_fdw', 'postgres_super', None)]
        srv_base = dict(
            schemas=schemas,
            relations=[(101, 2200, 't', 'r', 'control')],
            fdws=fdws,
            foreign_servers=[(401, 'srv_ext', 'srv_role', None, 16402)],
            depends=[('pg_foreign_data_wrapper', 16402, 'e')],
            fdw_usage=(('control', 16402), ('srv_role', 16402)),
        )

        def assert_case(ver, role_grants, expect_allow, **kwargs):
            row = _eval_restore_sql('a', server_version_num=ver, role_grants=role_grants, **kwargs)[0]
            self.assertTrue(row['acl'])
            if expect_allow:
                self.assertTrue(row['owners'])
                self._run_restore_case(server_version_num=ver, role_grants=role_grants, **kwargs)
            else:
                self.assertFalse(row['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(server_version_num=ver, role_grants=role_grants, **kwargs)

        for ver, deny_srv, allow_srv in (
            ('160000',
             {'postgres_super': {'SET': False, 'USAGE': False}, 'srv_role': {'SET': True, 'USAGE': False}},
             {'postgres_super': {'SET': False, 'USAGE': False}, 'srv_role': {'SET': True, 'USAGE': True}}),
            ('150000',
             {'postgres_super': {'MEMBER': False, 'USAGE': False}, 'srv_role': {'MEMBER': True, 'USAGE': False}},
             {'postgres_super': {'MEMBER': False, 'USAGE': False}, 'srv_role': {'MEMBER': True, 'USAGE': True}}),
        ):
            with self.subTest(ver=ver):
                # Plain server without user mappings passes SET/MEMBER-only.
                assert_case(ver, deny_srv, True, server_usage=(), **srv_base)

                # PUBLIC (umuser=0) and third-party ('app') mappings refuse SET/MEMBER-only
                # even when control has USAGE on the server, and pass with owner USAGE=True.
                for um_label, um_row in (
                    ('public', (16701, 0, 401)),
                    ('third_party', (16702, 'app', 401)),
                ):
                    with self.subTest(ver=ver, mapping=um_label):
                        assert_case(ver, deny_srv, False, user_mappings=[um_row],
                                    server_usage=(('control', 401),), **srv_base)
                        assert_case(ver, allow_srv, True, user_mappings=[um_row],
                                    server_usage=(), **srv_base)

                # Self mapping ('control'): fails without server USAGE or owner USAGE;
                # passes with either server USAGE or owner USAGE.
                self_um = [(16703, 'control', 401)]
                with self.subTest(ver=ver, mapping='self'):
                    assert_case(ver, deny_srv, False, user_mappings=self_um,
                                server_usage=(), **srv_base)
                    assert_case(ver, deny_srv, True, user_mappings=self_um,
                                server_usage=(('control', 401),), **srv_base)
                    assert_case(ver, allow_srv, True, user_mappings=self_um,
                                server_usage=(), **srv_base)

                # Extension-owned mapping on an extension server stays exempt; user-created PUBLIC
                # mapping on an extension server still refuses.
                ext_srv_case = dict(
                    schemas=schemas,
                    relations=[(101, 2200, 't', 'r', 'control')],
                    fdws=fdws,
                    foreign_servers=[(16430, 'ext_srv', 'postgres_super', None, 16402)],
                    fdw_usage=(),
                    server_usage=(),
                )
                assert_case(
                    ver, deny_srv, True,
                    user_mappings=[(16704, 0, 16430)],
                    depends=[('pg_foreign_data_wrapper', 16402, 'e'),
                             ('pg_foreign_server', 16430, 'e'),
                             ('pg_user_mapping', 16704, 'e')],
                    **ext_srv_case,
                )
                assert_case(
                    ver, deny_srv, False,
                    user_mappings=[(16705, 0, 16430)],
                    depends=[('pg_foreign_data_wrapper', 16402, 'e'),
                             ('pg_foreign_server', 16430, 'e')],
                    **ext_srv_case,
                )

    def test_dl125_remaining_catalogs_and_seclabels_require_owner_usage(self):
        # Claude R63 P2-1: pin pg_description and pg_seclabel -> owner USAGE on all remaining
        # checked catalogs (standalone enum/domain pg_type, pg_statistic_ext, pg_collation,
        # pg_conversion, pg_operator, pg_ts_config, pg_ts_dict, pg_foreign_server, pg_publication).
        base_schemas = [(2200, 'public', 'control')]
        fdw_schemas = [(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'control')]

        def assert_case(ver, role_grants, expect_allow, **kwargs):
            row = _eval_restore_sql('a', server_version_num=ver, role_grants=role_grants, **kwargs)[0]
            self.assertTrue(row['acl'])
            if expect_allow:
                self.assertTrue(row['owners'])
                self._run_restore_case(server_version_num=ver, role_grants=role_grants, **kwargs)
            else:
                self.assertFalse(row['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(server_version_num=ver, role_grants=role_grants, **kwargs)

        cases = (
            ('enum_type', 305, 'pg_type', dict(
                schemas=base_schemas, schema_create={('app', 2200, 'CREATE')},
                relations=(), types=[(305, 2200, 'ze', 0, 0, 'app', None, 'e')],
            )),
            ('domain_type', 306, 'pg_type', dict(
                schemas=base_schemas, schema_create={('app', 2200, 'CREATE')},
                relations=(), types=[(306, 2200, 'zd', 0, 0, 'app', None, 'd')],
            )),
            ('statistic_ext', 16450, 'pg_statistic_ext', dict(
                schemas=base_schemas, schema_create={('app', 2200, 'CREATE')},
                relations=[(101, 2200, 't', 'r', 'control', None)],
                statistics_ext=[(16450, 2200, 'stx1', 'app', 101)],
            )),
            ('collation', 16451, 'pg_collation', dict(
                schemas=base_schemas, schema_create={('app', 2200, 'CREATE')},
                relations=(), collations=[(16451, 2200, 'zcol', 'app')],
            )),
            ('conversion', 16452, 'pg_conversion', dict(
                schemas=base_schemas, schema_create={('app', 2200, 'CREATE')},
                relations=(), conversions=[(16452, 2200, 'zconv', 'app')],
            )),
            ('operator', 16453, 'pg_operator', dict(
                schemas=base_schemas, schema_create={('app', 2200, 'CREATE')},
                relations=(), operators=[(16453, 2200, '===', 'app')],
            )),
            ('ts_config', 16454, 'pg_ts_config', dict(
                schemas=base_schemas, schema_create={('app', 2200, 'CREATE')},
                relations=(), ts_configs=[(16454, 2200, 'zcfg', 'app')],
            )),
            ('ts_dict', 16455, 'pg_ts_dict', dict(
                schemas=base_schemas, schema_create={('app', 2200, 'CREATE')},
                relations=(), ts_dicts=[(16455, 2200, 'zdct', 'app')],
            )),
            ('foreign_server', 401, 'pg_foreign_server', dict(
                schemas=fdw_schemas,
                relations=(),
                fdws=[(16402, 'postgres_fdw', 'postgres_super', None)],
                foreign_servers=[(401, 'zsrv', 'app', None, 16402)],
                depends=[('pg_foreign_data_wrapper', 16402, 'e')],
                fdw_usage=(('control', 16402), ('app', 16402)),
            )),
            ('publication', 16456, 'pg_publication', dict(
                schemas=base_schemas,
                relations=(),
                db_create=('control', 'app'),
                publications=[(16456, 'zpub', 'app', False)],
            )),
        )

        for ver, deny_app, allow_app in (
            ('160000',
             {'postgres_super': {'SET': False, 'USAGE': False}, 'app': {'SET': True, 'USAGE': False}},
             {'postgres_super': {'SET': False, 'USAGE': False}, 'app': {'SET': True, 'USAGE': True}}),
            ('150000',
             {'postgres_super': {'MEMBER': False, 'USAGE': False}, 'app': {'MEMBER': True, 'USAGE': False}},
             {'postgres_super': {'MEMBER': False, 'USAGE': False}, 'app': {'MEMBER': True, 'USAGE': True}}),
        ):
            for label, oid, catalog, base_kwargs in cases:
                with self.subTest(ver=ver, catalog=label, meta='plain'):
                    assert_case(ver, deny_app, True, **base_kwargs)
                for meta_kind, meta_kwargs in (
                    ('comment', dict(descriptions=[(oid, catalog, 0, f'{label} doc')])),
                    ('seclabel', dict(seclabels=[(oid, catalog, 0, 'selinux', f'{label}_lbl')])),
                ):
                    with self.subTest(ver=ver, catalog=label, meta=meta_kind):
                        assert_case(ver, deny_app, False, **base_kwargs, **meta_kwargs)
                        assert_case(ver, allow_app, True, **base_kwargs, **meta_kwargs)

    def test_dl125_custom_schema_replay_authority_across_class_type_and_schema_objs(self):
        # Codex R64 P1-1: for non-public custom schemas (n.nspname <> 'public'), source-only
        # GRANT USAGE/CREATE ON SCHEMA extra TO control or obj_owner does not exist at replay
        # time before late schema ACLs run. Verify pg_class, pg_type, and _schema_obj_owner_check
        # (pg_proc, pg_operator) all distinguish source-only schema grants (REFUSE) from
        # replay-time USAGE inheritance on n.nspowner (PASS, including transitive USAGE) and
        # pre-existing public schema advance grants (PASS).
        obj_specs = (
            ('pg_class', lambda nsp: dict(relations=[(102, nsp, 't2', 'r', 'obj_owner')])),
            ('pg_class_view', lambda nsp: dict(relations=[(103, nsp, 'v2', 'v', 'obj_owner')])),
            ('pg_type', lambda nsp: dict(relations=[], types=[(302, nsp, 't_enum', 0, 0, 'obj_owner', None)])),
            ('pg_proc', lambda nsp: dict(relations=[], routines=[(202, nsp, 'fn_obj', 'obj_owner', None, 14, 'f', False, 0)])),
            ('pg_operator', lambda nsp: dict(relations=[], operators=[(16417, nsp, '===', 'obj_owner')])),
        )
        for ver in ('160000', '150000'):
            mem_key = 'SET' if ver == '160000' else 'MEMBER'
            for kind, make_obj in obj_specs:
                with self.subTest(ver=ver, kind=kind):
                    extra_schemas = [(2200, 'public', 'control'), (2201, 'extra', 'extra_owner')]
                    obj_extra = make_obj(2201)

                    # 1. Source-only grants where neither control nor obj_owner inherits extra_owner -> REFUSE.
                    src_grants = {
                        'extra_owner': {mem_key: True, 'USAGE': False},
                        'obj_owner': {mem_key: True, 'USAGE': kind == 'pg_class'},
                    }
                    src_create = {
                        ('control', 2201, 'USAGE'),
                        ('control', 2201, 'CREATE'),
                        ('obj_owner', 2201, 'CREATE'),
                    }
                    bad_both = _eval_restore_sql(
                        'a', server_version_num=ver, role_grants=src_grants,
                        schemas=extra_schemas, schema_create=src_create, **obj_extra,
                    )[0]
                    self.assertFalse(bad_both['owners'])
                    with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                        self._run_restore_case(
                            server_version_num=ver, role_grants=src_grants,
                            schemas=extra_schemas, schema_create=src_create, **obj_extra,
                        )

                    # 2. control inherits extra_owner, but obj_owner relies on source-only CREATE -> REFUSE.
                    ctl_only_grants = {
                        'extra_owner': {mem_key: True, 'USAGE': True},
                        'obj_owner': {mem_key: True, 'USAGE': kind == 'pg_class'},
                    }
                    bad_owner = _eval_restore_sql(
                        'a', server_version_num=ver, role_grants=ctl_only_grants,
                        schemas=extra_schemas, schema_create=src_create, **obj_extra,
                    )[0]
                    self.assertFalse(bad_owner['owners'])
                    with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                        self._run_restore_case(
                            server_version_num=ver, role_grants=ctl_only_grants,
                            schemas=extra_schemas, schema_create=src_create, **obj_extra,
                        )

                    # 3. obj_owner inherits extra_owner, but control lacks USAGE on extra_owner (and on
                    #    obj_owner so there is no transitive control -> obj_owner -> extra_owner path)
                    #    and relies on source-only USAGE+CREATE -> REFUSE.
                    ctl_no_usage_grants = {
                        'extra_owner': {mem_key: True, 'USAGE': False},
                        'obj_owner': {mem_key: True, 'USAGE': False},
                    }
                    bad_ctl = _eval_restore_sql(
                        'a', server_version_num=ver, role_grants=ctl_no_usage_grants,
                        role_memberships={('obj_owner', 'extra_owner'): {'USAGE': True}},
                        schemas=extra_schemas, schema_create=src_create, **obj_extra,
                    )[0]
                    self.assertFalse(bad_ctl['owners'])
                    with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                        self._run_restore_case(
                            server_version_num=ver, role_grants=ctl_no_usage_grants,
                            role_memberships={('obj_owner', 'extra_owner'): {'USAGE': True}},
                            schemas=extra_schemas, schema_create=src_create, **obj_extra,
                        )

                    # 4. Replay-time authority: control inherits extra_owner AND obj_owner transitively
                    #    inherits extra_owner (obj_owner -> grp -> extra_owner) -> PASS (no explicit ACL needed).
                    good_replay = _eval_restore_sql(
                        'a', server_version_num=ver, role_grants=ctl_only_grants,
                        role_memberships={('obj_owner', 'grp'): {'USAGE': True}, ('grp', 'extra_owner'): {'USAGE': True}},
                        schemas=extra_schemas, **obj_extra,
                    )[0]
                    self.assertTrue(good_replay['owners'])
                    self._run_restore_case(
                        server_version_num=ver, role_grants=ctl_only_grants,
                        role_memberships={('obj_owner', 'grp'): {'USAGE': True}, ('grp', 'extra_owner'): {'USAGE': True}},
                        schemas=extra_schemas, **obj_extra,
                    )

                    # 5. Pre-existing public schema owned by pub_owner with granted USAGE+CREATE -> PASS.
                    pub_schemas = [(2200, 'public', 'pub_owner')]
                    pub_grants = {
                        'pub_owner': {mem_key: True, 'USAGE': False},
                        'obj_owner': {mem_key: True, 'USAGE': True},
                    }
                    pub_create = {
                        ('control', 2200, 'USAGE'),
                        ('control', 2200, 'CREATE'),
                        ('obj_owner', 2200, 'CREATE'),
                    }
                    good_pub = _eval_restore_sql(
                        'a', server_version_num=ver, role_grants=pub_grants,
                        schemas=pub_schemas, schema_create=pub_create, **make_obj(2200),
                    )[0]
                    self.assertTrue(good_pub['owners'])
                    self._run_restore_case(
                        server_version_num=ver, role_grants=pub_grants,
                        schemas=pub_schemas, schema_create=pub_create, **make_obj(2200),
                    )

    def test_dl125_foreign_table_partition_and_inherit_require_owner_and_parent_usage(self):
        # Codex R68 P1 regression: a plain detached foreign table (relkind='f', no
        # triggers/defaults/constraints/metadata, not a partition or pg_inherits child)
        # passes with SET/MEMBER-only, whereas a foreign partition (relispartition=True)
        # or pg_inherits child requires effective USAGE on both its owner and every
        # pg_inherits parent owner (including extension-owned parents) on PG14 and PG16+.
        for token in ('relispartition', 'pg_catalog.pg_inherits'):
            self.assertIn(token, pg.RESTORE)
            self.assertIn(token, pg.RESTORE_PG14)

        schemas = [(11, 'pg_catalog', 'postgres_super'), (2200, 'public', 'control')]
        fdws = [(16402, 'postgres_fdw', 'postgres_super', None)]
        foreign_servers = [(16430, 'ext_srv', 'postgres_super', None, 16402)]
        foreign_tables = [(101, 16430)]
        base_depends = [('pg_foreign_data_wrapper', 16402, 'e'), ('pg_foreign_server', 16430, 'e')]

        def assert_case(ver, role_grants, expect_allow, **kwargs):
            row = _eval_restore_sql('a', server_version_num=ver, role_grants=role_grants, **kwargs)[0]
            self.assertTrue(row['acl'])
            if expect_allow:
                self.assertTrue(row['owners'])
                self._run_restore_case(server_version_num=ver, role_grants=role_grants, **kwargs)
            else:
                self.assertFalse(row['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(server_version_num=ver, role_grants=role_grants, **kwargs)

        for ver in ('140000', '160000'):
            mem_key = 'SET' if ver == '160000' else 'MEMBER'
            deny_app = {
                'postgres_super': {mem_key: False, 'USAGE': False},
                'app': {mem_key: True, 'USAGE': False},
            }
            allow_app = {
                'postgres_super': {mem_key: False, 'USAGE': False},
                'app': {mem_key: True, 'USAGE': True},
            }
            base_case = dict(
                schemas=schemas,
                schema_create={('app', 2200, 'CREATE')},
                fdws=fdws,
                foreign_servers=foreign_servers,
                foreign_tables=foreign_tables,
                fdw_usage=(),
                server_usage=(('control', 16430),),
            )
            with self.subTest(ver=ver):
                # (a) Plain detached foreign table (not partition / pg_inherits child) passes SET/MEMBER-only.
                assert_case(
                    ver, deny_app, True,
                    relations=[(101, 2200, 'ft', 'f', 'app', None, 0, False)],
                    inherits=(),
                    depends=base_depends,
                    **base_case,
                )

                # (b) Attached foreign partition or pg_inherits child owned by app with USAGE=False -> REFUSE,
                # (c) and when control inherits app (USAGE=True) -> PASS.
                for label, rels, inh in (
                    ('partition_with_parent',
                     [(101, 2200, 'ft', 'f', 'app', None, 0, True),
                      (102, 2200, 'p', 'p', 'control', None)],
                     [(101, 102)]),
                    ('relispartition_only',
                     [(101, 2200, 'ft', 'f', 'app', None, 0, True)],
                     ()),
                    ('inherits_child',
                     [(101, 2200, 'ft', 'f', 'app', None, 0, False),
                      (102, 2200, 'p', 'r', 'control', None)],
                     [(101, 102)]),
                ):
                    with self.subTest(ver=ver, case=label):
                        assert_case(ver, deny_app, False, relations=rels, inherits=inh,
                                    depends=base_depends, **base_case)
                        assert_case(ver, allow_app, True, relations=rels, inherits=inh,
                                    depends=base_depends, **base_case)

                # (d) Foreign partition / inherits child attached to an extension-owned parent whose
                # owner (postgres_super) control does NOT inherit (USAGE=False) -> REFUSE, even when
                # control inherits or owns the child foreign table itself.
                for ft_owner, is_part, label in (
                    ('app', True, 'ext_parent_partition_app'),
                    ('control', True, 'ext_parent_partition_control'),
                    ('control', False, 'ext_parent_inherits_control'),
                ):
                    with self.subTest(ver=ver, case=label):
                        assert_case(
                            ver, allow_app, False,
                            relations=[
                                (101, 2200, 'ft', 'f', ft_owner, None, 0, is_part),
                                (102, 2200, 'ext_p', 'p', 'postgres_super', None),
                            ],
                            inherits=[(101, 102)],
                            depends=base_depends + [('pg_class', 102, 'e')],
                            **base_case,
                        )

    def test_dl125_cyclic_views_require_owner_usage(self):
        # Codex R69 P1-1 regression: views participating in rewrite/object dependency
        # cycles (where pg_dump can emit a dummy view + deferred CREATE OR REPLACE VIEW)
        # must require effective inherited owner USAGE on both PG15 and PG16+, while
        # acyclic plain views (including realistic PG self-RTE pg_depend edges) pass
        # with SET/MEMBER-only ownership.
        for token in ('WITH RECURSIVE', '_dep_edge', '_cycle_seed', '_obj_dep'):
            self.assertIn(token, pg.RESTORE)
            self.assertIn(token, pg.RESTORE_PG14)

        schemas = [(2200, 'public', 'control')]
        schema_create = {('app', 2200, 'CREATE')}

        def assert_case(ver, role_grants, expect_allow, **kwargs):
            row = _eval_restore_sql(
                'a', server_version_num=ver, role_grants=role_grants,
                schemas=schemas, schema_create=schema_create, **kwargs,
            )[0]
            self.assertTrue(row['acl'])
            if expect_allow:
                self.assertTrue(row['owners'])
                self._run_restore_case(
                    server_version_num=ver, role_grants=role_grants,
                    schemas=schemas, schema_create=schema_create, **kwargs,
                )
            else:
                self.assertFalse(row['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        server_version_num=ver, role_grants=role_grants,
                        schemas=schemas, schema_create=schema_create, **kwargs,
                    )

        for ver in ('150000', '160000'):
            mem_key = 'SET' if ver == '160000' else 'MEMBER'
            deny_grants = {'app': {mem_key: True, 'USAGE': False}}
            allow_grants = {'app': {mem_key: True, 'USAGE': True}}
            with self.subTest(ver=ver):
                # 1) Mutual 2-view cycle (v1 <-> v2): SET/MEMBER-only fails, USAGE passes.
                mutual_kwargs = dict(
                    relations=[
                        (101, 2200, 'v1', 'v', 'app', None),
                        (102, 2200, 'v2', 'v', 'app', None),
                    ],
                    rules=[
                        (19001, 101, '_RETURN', '1'),
                        (19002, 102, '_RETURN', '1'),
                    ],
                    deps=[
                        ('pg_rewrite', 19001, 'i', 'pg_class', 101),
                        ('pg_rewrite', 19001, 'n', 'pg_class', 102),
                        ('pg_rewrite', 19002, 'i', 'pg_class', 102),
                        ('pg_rewrite', 19002, 'n', 'pg_class', 101),
                    ],
                )
                assert_case(ver, deny_grants, False, **mutual_kwargs)
                assert_case(ver, allow_grants, True, **mutual_kwargs)

                # 2) Transitive 3-view cycle (v1 -> v2 -> v3 -> v1).
                tri_kwargs = dict(
                    relations=[
                        (101, 2200, 'v1', 'v', 'app', None),
                        (102, 2200, 'v2', 'v', 'app', None),
                        (103, 2200, 'v3', 'v', 'app', None),
                    ],
                    rules=[
                        (19001, 101, '_RETURN', '1'),
                        (19002, 102, '_RETURN', '1'),
                        (19003, 103, '_RETURN', '1'),
                    ],
                    deps=[
                        ('pg_rewrite', 19001, 'i', 'pg_class', 101),
                        ('pg_rewrite', 19001, 'n', 'pg_class', 102),
                        ('pg_rewrite', 19002, 'i', 'pg_class', 102),
                        ('pg_rewrite', 19002, 'n', 'pg_class', 103),
                        ('pg_rewrite', 19003, 'i', 'pg_class', 103),
                        ('pg_rewrite', 19003, 'n', 'pg_class', 101),
                    ],
                )
                assert_case(ver, deny_grants, False, **tri_kwargs)
                assert_case(ver, allow_grants, True, **tri_kwargs)

                # 3) View-function-rowtype cycle (v1 -> proc -> v1.reltype -> v1).
                proc_cycle_kwargs = dict(
                    relations=[
                        (101, 2200, 'v1', 'v', 'app', None, 301),
                    ],
                    types=[
                        (301, 2200, 'v1', 101, 0, 'app'),
                    ],
                    routines=[
                        (401, 2200, 'fn_v1', 'app'),
                    ],
                    rules=[
                        (19001, 101, '_RETURN', '1'),
                    ],
                    deps=[
                        ('pg_rewrite', 19001, 'i', 'pg_class', 101),
                        ('pg_rewrite', 19001, 'n', 'pg_proc', 401),
                        ('pg_proc', 401, 'n', 'pg_type', 301),
                        ('pg_type', 301, 'i', 'pg_class', 101),
                    ],
                )
                assert_case(ver, deny_grants, False, **proc_cycle_kwargs)
                assert_case(ver, allow_grants, True, **proc_cycle_kwargs)

                # 4) Independent and acyclic views (v1, v2 -> v1) with realistic PG self-RTE
                # pg_depend edges ('i' and 'n') pass SET/MEMBER-only (USAGE=False).
                acyclic_kwargs = dict(
                    relations=[
                        (101, 2200, 'v1', 'v', 'app', None),
                        (102, 2200, 'v2', 'v', 'app', None),
                    ],
                    rules=[
                        (19001, 101, '_RETURN', '1'),
                        (19002, 102, '_RETURN', '1'),
                    ],
                    deps=[
                        ('pg_rewrite', 19001, 'i', 'pg_class', 101),
                        ('pg_rewrite', 19001, 'n', 'pg_class', 101),
                        ('pg_rewrite', 19002, 'i', 'pg_class', 102),
                        ('pg_rewrite', 19002, 'n', 'pg_class', 102),
                        ('pg_rewrite', 19002, 'n', 'pg_class', 101),
                    ],
                )
                assert_case(ver, deny_grants, True, **acyclic_kwargs)

    def test_dl125_cyclic_domain_and_foreign_table_constraints_require_owner_usage(self):
        # Codex R70 P1 regression: standalone domains (CHECK or DEFAULT cycles) and
        # foreign tables (validated CHECK cycles) participating in pg_depend cycles
        # through routines/internal types back to themselves must require effective
        # inherited owner USAGE on both PG15 (MEMBER) and PG16+ (SET), while ordinary
        # acyclic validated CHECK constraints still pass with SET/MEMBER-only.
        schemas = [(2200, 'public', 'control')]
        schema_create = {('app', 2200, 'CREATE')}

        def assert_case(ver, role_grants, expect_allow, **kwargs):
            row = _eval_restore_sql(
                'a', server_version_num=ver, role_grants=role_grants,
                schemas=schemas, schema_create=schema_create, **kwargs,
            )[0]
            self.assertTrue(row['acl'])
            if expect_allow:
                self.assertTrue(row['owners'])
                self._run_restore_case(
                    server_version_num=ver, role_grants=role_grants,
                    schemas=schemas, schema_create=schema_create, **kwargs,
                )
            else:
                self.assertFalse(row['owners'])
                with self.assertRaisesRegex(sm.Refusal, '^BACKUP_CONSISTENCY_UNPROVABLE$'):
                    self._run_restore_case(
                        server_version_num=ver, role_grants=role_grants,
                        schemas=schemas, schema_create=schema_create, **kwargs,
                    )

        for ver in ('150000', '160000'):
            mem_key = 'SET' if ver == '160000' else 'MEMBER'
            deny_grants = {'app': {mem_key: True, 'USAGE': False}}
            allow_grants = {'app': {mem_key: True, 'USAGE': True}}
            with self.subTest(ver=ver):
                # 1) Codex exact domain CHECK cycle: pos_int -> chk_pos -> ok -> _pos_int -> pos_int.
                domain_check_cycle = dict(
                    relations=(),
                    types=[
                        (305, 2200, 'pos_int', 0, 306, 'app', None, 'd'),
                        (306, 2200, '_pos_int', 0, 0, 'app', None, 'b'),
                    ],
                    routines=[(401, 2200, 'ok', 'control')],
                    constraints=[(19301, 0, 305, 'chk_pos', True)],
                    deps=[
                        ('pg_constraint', 19301, 'a', 'pg_type', 305),
                        ('pg_constraint', 19301, 'n', 'pg_proc', 401),
                        ('pg_proc', 401, 'n', 'pg_type', 306),
                        ('pg_type', 306, 'i', 'pg_type', 305),
                    ],
                )
                assert_case(ver, deny_grants, False, **domain_check_cycle)
                assert_case(ver, allow_grants, True, **domain_check_cycle)

                # 2) Ordinary inline validated domain CHECK (no cycle back to pos_int/_pos_int)
                #    still passes with USAGE=False even with the direct ownership edge.
                domain_check_acyclic = dict(
                    relations=(),
                    types=[
                        (305, 2200, 'pos_int', 0, 306, 'app', None, 'd'),
                        (306, 2200, '_pos_int', 0, 0, 'app', None, 'b'),
                    ],
                    routines=[(401, 2200, 'ok', 'control')],
                    constraints=[(19301, 0, 305, 'chk_pos', True)],
                    deps=[
                        ('pg_constraint', 19301, 'a', 'pg_type', 305),
                        ('pg_constraint', 19301, 'n', 'pg_proc', 401),
                        ('pg_proc', 401, 'n', 'pg_type', 23),
                        ('pg_type', 306, 'i', 'pg_type', 305),
                    ],
                )
                assert_case(ver, deny_grants, True, **domain_check_acyclic)

                # 3) Domain DEFAULT cycle: t -> proc -> _t -> t.
                domain_default_cycle = dict(
                    relations=(),
                    types=[
                        (305, 2200, 'pos_int', 0, 306, 'app', None, 'd'),
                        (306, 2200, '_pos_int', 0, 0, 'app', None, 'b'),
                    ],
                    routines=[(401, 2200, 'def_pos', 'control')],
                    deps=[
                        ('pg_type', 305, 'n', 'pg_proc', 401),
                        ('pg_proc', 401, 'n', 'pg_type', 306),
                        ('pg_type', 306, 'i', 'pg_type', 305),
                    ],
                )
                assert_case(ver, deny_grants, False, **domain_default_cycle)
                assert_case(ver, allow_grants, True, **domain_default_cycle)

                # 4) Foreign-table validated CHECK cycle: ft -> con -> proc -> _ft -> ft.
                ft_check_cycle = dict(
                    relations=[(101, 2200, 'ft', 'f', 'app', None, 301)],
                    foreign_servers=[(501, 'fs', 'control')],
                    foreign_tables=[(101, 501)],
                    types=[
                        (301, 2200, 'ft', 101, 302, 'app', None, 'c'),
                        (302, 2200, '_ft', 0, 0, 'app', None, 'b'),
                    ],
                    routines=[(401, 2200, 'ok_ft', 'control')],
                    constraints=[(19201, 101, 0, 'chk_ft', True)],
                    deps=[
                        ('pg_constraint', 19201, 'a', 'pg_class', 101),
                        ('pg_constraint', 19201, 'n', 'pg_proc', 401),
                        ('pg_proc', 401, 'n', 'pg_type', 302),
                        ('pg_type', 302, 'i', 'pg_type', 301),
                        ('pg_type', 301, 'i', 'pg_class', 101),
                    ],
                )
                assert_case(ver, deny_grants, False, **ft_check_cycle)
                assert_case(ver, allow_grants, True, **ft_check_cycle)

                # 5) Ordinary acyclic foreign-table validated CHECK passes with USAGE=False.
                ft_check_acyclic = dict(
                    relations=[(101, 2200, 'ft', 'f', 'app', None, 301)],
                    foreign_servers=[(501, 'fs', 'control')],
                    foreign_tables=[(101, 501)],
                    types=[
                        (301, 2200, 'ft', 101, 302, 'app', None, 'c'),
                        (302, 2200, '_ft', 0, 0, 'app', None, 'b'),
                    ],
                    routines=[(401, 2200, 'ok_ft', 'control')],
                    constraints=[(19201, 101, 0, 'chk_ft', True)],
                    deps=[
                        ('pg_constraint', 19201, 'a', 'pg_class', 101),
                        ('pg_constraint', 19201, 'n', 'pg_proc', 401),
                        ('pg_proc', 401, 'n', 'pg_type', 23),
                        ('pg_type', 302, 'i', 'pg_type', 301),
                        ('pg_type', 301, 'i', 'pg_class', 101),
                    ],
                )
                assert_case(ver, deny_grants, True, **ft_check_acyclic)
