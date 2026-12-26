import base64
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
STAGE = Path(__file__).resolve().parents[2]
from deploy_local.py import compose_gen, secrets_mgr as sm


def external_values():
    return {'deployment.mode':'storage-only',
            **{'database.external_'+name+'_url':f'postgres://{role}:test@pg.invalid/{db}'
               for name, role, db in [('admin','control','postgres'), ('mega2','app','main'),
                                      ('mega2_migrator','migrate','main'), ('export','reader','main')]}}


def plan():
    return sm.external_plan(external_values(), 'storage-only')


_BASE_OIDS = {'app': 16390, 'control': 16385, 'reader': 16386, 'migrate': 16387}


class Catalog:
    def __init__(self):
        self.roles = {r:dict(oid=_BASE_OIDS[r], role=r, superuser=False, inherit=True, login=True,
                            create_role=r=='control', create_db=True, bypass_rls=False,
                            signal=r=='control', connlimit=4)
                      for r in ('app','control','reader','migrate')}
        self.dbs = {db:dict(db=db, owner='control', acl=['snapshot'],
                            settings=[{'role': 0, 'config': ['work_mem=4MB']}],
                    direct=['control','reader','migrate','app'] if db=='main' else [],
                    active=[], dependencies=[]) for db in ('main','postgres','B')}
        self.members = [dict(member='control', parent='app', admin=True, inherit=False, set_option=False)]
        self.acls = {}
        self.default_acls = {}
        self.schema_privs = {}
        self.create = True
        self.db_create = True
        self.calls = []
        self.hooks = {}
        self.server_version_num = 160000

    def _role_rows(self):
        rows = copy.deepcopy(list(self.roles.values()))
        used = {r['oid'] for r in rows if r.get('role') in _BASE_OIDS and isinstance(r.get('oid'), int)}
        nxt = 16400
        for r in rows:
            if r.get('role') not in _BASE_OIDS and (not isinstance(r.get('oid'), int) or r.get('oid') in used):
                while nxt in used:
                    nxt += 1
                r['oid'] = nxt
            if isinstance(r.get('oid'), int):
                used.add(r['oid'])
        return rows

    def _serialize_db_row(self, row, name_to_oid, unknown_oids, nxt_unknown):
        out = copy.deepcopy(row)
        out.setdefault('datallowconn', True)
        out.setdefault('datconnlimit', -1)
        out.setdefault('db_oid', {'postgres': 1, 'main': 16384, 'B': 16385, 'alpha': 16386, 'web': 16400}.get(out.get('db'), 16401))
        if 'public_connect' not in out:
            out['public_connect'] = ('PUBLIC' in (out.get('direct') or ()) and 'PUBLIC' not in name_to_oid)
        def _oid_for(role_name):
            if role_name in name_to_oid:
                return name_to_oid[role_name]
            if role_name not in unknown_oids:
                while nxt_unknown[0] in name_to_oid.values() or nxt_unknown[0] in unknown_oids.values():
                    nxt_unknown[0] += 1
                unknown_oids[role_name] = nxt_unknown[0]
            return unknown_oids[role_name]
        if 'direct_oids' not in out:
            direct_names = [x for x in (out.get('direct') or ()) if not (x == 'PUBLIC' and 'PUBLIC' not in name_to_oid)]
            out['direct_oids'] = sorted({_oid_for(x) for x in direct_names})
        if 'grantee_oids' not in out:
            g_names = set(out.get('grantees') or ()) | {
                x for x in (out.get('direct') or ()) if not (x == 'PUBLIC' and 'PUBLIC' not in name_to_oid)
            }
            out['grantee_oids'] = sorted({_oid_for(x) for x in g_names})
        return out

    def _norm_acl_rows(self, db):
        rows = copy.deepcopy(self.acls.get(db, [{'schema': 'public', 'nspacl': ['app=UC/control'],
                                                 'relname': None, 'relacl': None, 'owner': None}]))
        schema_oids = {}
        for idx, r in enumerate(rows):
            r.setdefault('nspowner', 16385)
            s_oid = schema_oids.setdefault(r['schema'], 2200 + len(schema_oids))
            r.setdefault('nspoid', s_oid)
            if r.get('relname') is not None:
                r.setdefault('kind', 'r')
                r.setdefault('reloid', 101 + idx)
            else:
                r.setdefault('kind', None)
                r.setdefault('reloid', None)
        return rows

    def __call__(self, dsn, db, sql, params=()):
        if isinstance(sql, (list, tuple)):
            assert not params and db != 'postgres' and db in self.dbs
            self.calls.append((db, list(sql)))
            acl_rows = self._norm_acl_rows(db)
            schemas = []
            seen_schemas = {}
            tables = []
            for idx, item in enumerate(acl_rows):
                schema = item['schema']
                if schema not in seen_schemas:
                    s_oid = item.get('nspoid') or (2200 + len(seen_schemas))
                    seen_schemas[schema] = s_oid
                    schemas.append({'oid': s_oid, 'schema': schema, 'allowed': True})
                if item.get('relname'):
                    tables.append({
                        'oid': item.get('reloid') or (101 + idx),
                        'nspoid': item.get('nspoid') or seen_schemas[schema],
                        'schema': schema, 'name': item['relname'],
                        'kind': item.get('kind') or 'r',
                        'populated': True, 'selectable': True, 'rls': False, 'force': False,
                        'bypass': False, 'owner': False,
                    })
            return [schemas, tables, schemas, tables]
        assert sql.strip().startswith(('SELECT', 'WITH RECURSIVE')) and not (params and 'pg_prepared_xacts' not in sql)
        assert db in self.dbs
        self.calls.append((db, sql))
        if 'pg_prepared_xacts' in sql:
            assert db == 'postgres' and '//control:' in dsn and isinstance(params, tuple) and len(params) == 1
            return []
        if 'AS server_version_num' in sql:
            assert db == 'postgres' and '//control:' in dsn
            return [{'server_version_num': self.server_version_num}]
        if 'has_database_privilege' in sql:
            if "'CREATE'" in sql and 'current_database()' in sql and '//control:' in dsn and db != 'postgres':
                return [{'create_db': True, 'owners': True, 'acl': True, 'no_large_objects': True,
                         'acls': self._norm_acl_rows(db),
                         'default_acls': copy.deepcopy(self.default_acls.get(db, []))}]
        if 'has_sequence_privilege' in sql:
            assert ('//control:' in dsn or ':test@' in dsn) and db != 'postgres'
            return []
        if 'has_usage' in sql and 'has_create' in sql:
            assert '//control:' in dsn and db != 'postgres' and "'USAGE'" in sql and "'CREATE'" in sql
            hook = self.hooks.get('SCHEMA_PRIVS')
            if hook:
                hook(self, dsn, db, sql)
            oid_to_role = {
                r['oid']: r['role']
                for r in self._role_rows()
                if isinstance(r.get('oid'), int) and isinstance(r.get('role'), str)
            }
            in_part = sql.split('r.oid IN (', 1)[1].split(')', 1)[0]
            req_roles = [oid_to_role[int(tok.strip())] for tok in in_part.split(',') if tok.strip()]
            priv_map = self.schema_privs.get(db, {})
            return [
                {
                    'role': rname,
                    'has_usage': priv_map.get(rname, {}).get('usage', True),
                    'has_create': priv_map.get(rname, {}).get('create', True),
                }
                for rname in sorted(req_roles)
            ]
        if 'has_schema_privilege' in sql:
            assert ':test@' in dsn and '//control:' not in dsn and db != 'postgres' and "'CREATE'" in sql
            hook = self.hooks.get('CREATE')
            if hook:
                hook(self, dsn, db, sql)
            return [dict(allowed=self.create)]
        if 'has_database_privilege' in sql:
            assert ':test@' in dsn and '//control:' not in dsn and db != 'postgres' and "'CREATE'" in sql
            hook = self.hooks.get('DB_CREATE')
            if hook:
                hook(self, dsn, db, sql)
            return [dict(allowed=self.db_create)]
        assert '//control:' in dsn
        if 'pg_default_acl' in sql:
            assert db != 'postgres' and 'defaclacl' in sql and 'defaclobjtype' in sql
            hook = self.hooks.get('DEFAULT_ACL')
            if hook:
                hook(self, dsn, db, sql)
            return copy.deepcopy(self.default_acls.get(db, []))
        if 'pg_namespace' in sql:
            assert db != 'postgres' and 'nspowner::bigint AS nspowner' in sql and 'relacl' in sql and 'nspacl' in sql
            hook = self.hooks.get('ACL')
            if hook:
                hook(self, dsn, db, sql)
            return self._norm_acl_rows(db)
        assert db == 'postgres'
        if 'pg_database' in sql:
            assert all(s in sql for s in [
                'datacl', 'datallowconn', 'datconnlimit', 'aclexplode', 'pg_stat_activity', 'pg_shdepend',
                'pg_db_role_setting', 'setrole::bigint', 'public_connect', 'direct_oids', 'grantee_oids',
            ])
            hook = self.hooks.get('DB')
            if hook:
                hook(self, dsn, db, sql)
            where = sql.split('FROM pg_catalog.pg_database', 1)[1]
            name_to_oid = {
                r['role']: r['oid']
                for r in self._role_rows()
                if isinstance(r.get('role'), str) and isinstance(r.get('oid'), int) and r['oid'] > 0
            }
            nxt_unknown = [90000]
            unknown_oids = {}
            rows = []
            for row in self.dbs.values():
                if "datname <> 'template0'" in where:
                    keep = row.get('db') != 'template0'
                elif 'datallowconn' in where:
                    is_tpl = row.get('datistemplate', False)
                    allow_conn = row.get('datallowconn', True)
                    has_sess = bool(row.get('active'))
                    keep = (not is_tpl) or allow_conn or ('EXISTS' in where and has_sess)
                elif 'datistemplate' in where:
                    keep = not row.get('datistemplate', False)
                else:
                    keep = True
                if keep:
                    rows.append(self._serialize_db_row(row, name_to_oid, unknown_oids, nxt_unknown))
            return rows
        if 'pg_auth_members' in sql:
            hook = self.hooks.get('MEMBER')
            if hook:
                hook(self, dsn, db, sql)
            rows = copy.deepcopy(self.members)
            for row in rows:
                row.setdefault('grantor_oid', 16385)
                if 'direct_inherit' not in row and 'inherit' in row:
                    row['direct_inherit'] = row['inherit']
                if 'direct_set' not in row and 'set_option' in row:
                    row['direct_set'] = row['set_option']
            return rows
        if 'pg_roles' in sql:
            assert all(s in sql for s in [
                'oid::bigint AS oid', 'rolsuper AS superuser', 'rolinherit AS inherit',
                'rolcreaterole', 'rolcreatedb', 'rolbypassrls AS bypass_rls', 'rolconnlimit',
            ])
            hook = self.hooks.get('ROLE')
            if hook:
                hook(self, dsn, db, sql)
            case = re.search(
                r"CASE\s+WHEN\s+current_setting\('server_version_num'\)::int\s*>=\s*(\d+)\s+"
                r"THEN\s+pg_has_role\(oid,\s*'pg_signal_backend',\s*'(USAGE|MEMBER)'\)\s+"
                r"ELSE\s+pg_has_role\(oid,\s*'pg_signal_backend',\s*'(USAGE|MEMBER)'\)",
                sql, re.S)
            rows = []
            for item in self._role_rows():
                if 'signal_member' in item or 'signal_usage' in item:
                    mem = item.pop('signal_member', item['signal'])
                    use = item.pop('signal_usage', item['signal'])
                    if case:
                        threshold = int(case.group(1))
                        chosen = case.group(2) if self.server_version_num >= threshold else case.group(3)
                        item['signal'] = use if chosen == 'USAGE' else mem
                    elif "'USAGE'" in sql and "'MEMBER'" not in sql:
                        item['signal'] = use
                    elif "'MEMBER'" in sql and "'USAGE'" not in sql:
                        item['signal'] = mem
                rows.append(item)
            return rows
        raise AssertionError(sql)


class RoleChecks(unittest.TestCase):
    def setUp(self):
        self.plan = plan()
        self.catalog = Catalog()

    def test_dl85_snapshot_readonly_and_scoped(self):
        self.catalog.dbs['main']['datconnlimit'] = 7
        before = copy.deepcopy(self.catalog.dbs)
        result = sm.role_precheck(self.plan, self.catalog)
        self.assertEqual(result['managed_roles'], ['app'])
        self.assertEqual(result['control_and_migrator_roles'], ['control','migrate','reader'])
        self.assertEqual(result['absent_dbs'], [])
        state = result['external_pg_lock_state']
        self.assertEqual(state['orig_managed_db_acl'], {'main':['snapshot']})
        self.assertEqual(state['orig_managed_db_settings'], {'main':[{'role': 0, 'config': ['work_mem=4MB']}]})
        self.assertEqual(state['orig_connlimit'], {'main': 7})
        self.assertEqual(state['orig_role_connlimits']['migrate'], 4)
        self.assertEqual(state['orig_schema_table_acl']['main'][0]['schema'], 'public')
        self.assertEqual(state['orig_schema_table_acl']['main'][0]['nspowner'], 16385)
        self.assertEqual(state['orig_schema_table_acl']['main'][0]['nspacl'], ['app=UC/control'])
        self.assertEqual(state['orig_default_acl'], {'main': []})
        self.assertEqual(state['orig_role_privs']['app'], {
            'oid': _BASE_OIDS['app'], 'superuser': False, 'inherit': True,
            'create_role': False, 'create_db': True, 'login': True,
            'bypass_rls': False, 'connlimit': 4, 'signal': False,
        })
        self.assertEqual(state['orig_role_memberships'], [
            {'grantor_oid': 16385, 'member': 'control', 'parent': 'app', 'admin': True,
             'direct_inherit': False, 'direct_set': False, 'inherit': False, 'set_option': False},
        ])
        self.assertEqual(state['absent_dbs'], [])
        self.assertEqual(state['lock_phase'], 'unmodified')
        self.assertEqual(state['apply_order'], ['main'])
        self.assertEqual(result['statements'], ['REVOKE CONNECT ON DATABASE "main" FROM PUBLIC, "app"'])
        self.assertEqual(before, self.catalog.dbs)
        self.catalog.dbs['main']['acl'].clear()
        self.assertEqual(state['orig_managed_db_acl']['main'], ['snapshot'])

    def test_dl85_disjoint_non_superuser(self):
        for role in ('control','reader','app','migrate'):
            with self.subTest(role=role), self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SUPERUSER_FORBIDDEN'):
                c = Catalog()
                c.roles[role]['superuser'] = True
                sm.role_precheck(self.plan, c)
        self.plan['roles']['export'] = 'app'
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_ROLE_OVERLAP'):
            sm.role_precheck(self.plan, self.catalog)
        self.assertEqual(self.catalog.calls, [])
        p_owner_ov = plan()
        p_owner_ov['owner'] = 'app'
        c_owner_ov = Catalog()
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_ROLE_OVERLAP'):
            sm.role_precheck(p_owner_ov, c_owner_ov)
        self.assertEqual(c_owner_ov.calls, [])
        p2 = plan()
        self.catalog.members.append(dict(member='app', parent='reader', admin=False, inherit=True, set_option=False))
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_ROLE_OVERLAP'):
            sm.role_precheck(p2, self.catalog)

    def test_dl85_admin_option_createrole_schema_create(self):
        self.catalog.roles['control']['create_role'] = False
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CREATEROLE_REQUIRED'):
            sm.role_precheck(self.plan, self.catalog)
        with self.subTest(case='reader_has_createrole_admin_lacks'):
            c_cr = Catalog()
            c_cr.roles['control']['create_role'] = False
            c_cr.roles['reader']['create_role'] = True
            with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CREATEROLE_REQUIRED'):
                sm.role_precheck(self.plan, c_cr)
        self.catalog.roles['control']['create_role'] = True
        self.catalog.members.clear()
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_ADMIN_OPTION_REQUIRED'):
            sm.role_precheck(self.plan, self.catalog)
        self.catalog = Catalog()
        self.catalog.create = False
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SCHEMA_CREATE_REQUIRED'):
            sm.role_precheck(self.plan, self.catalog)
        self.catalog = Catalog()
        self.catalog.dbs['main']['owner'] = 'reader'
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_REVOKE_AUTHORITY_REQUIRED'):
            sm.role_precheck(self.plan, self.catalog)

    def test_dl85_explicit_export_connect_and_unrelated_grantee(self):
        for direct in (['app','control','migrate'], ['control','migrate','PUBLIC'], ['app','control','reader','migrate','third']):
            with self.subTest(direct=direct):
                c = Catalog()
                c.dbs['main']['direct'] = direct
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_DIRECT_CONNECT_REQUIRED'):
                    sm.role_precheck(self.plan, c)

    def test_dl85_reject_public_even_with_explicit_controls(self):
        self.catalog.dbs['main']['direct'].append('PUBLIC')
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_DIRECT_CONNECT_REQUIRED'):
            sm.role_precheck(self.plan, self.catalog)

    def test_dl85_migrator_must_cover_existing_website_owner(self):
        self.plan['roles']['migrator'] = 'migrate'
        self.plan['business']['megaui'] = ('app','main')
        self.plan['urls']['megaui'] = self.plan['urls']['mega2']
        self.catalog.acls['main'] = [{'schema':'public','relname':'repo','relacl':None,'nspacl':None,'owner':'app'}]
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_ROLE_OVERLAP'):
            sm.role_precheck(self.plan, self.catalog)
        c2 = Catalog()
        c2.roles['stranger'] = dict(c2.roles['app'], role='stranger', login=False)
        c2.dbs['main']['direct'].append('stranger')
        c2.acls['main'] = [{'schema':'public','relname':'repo','relacl':None,'nspacl':None,'owner':'stranger'}]
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_OWNER_UNREACHABLE'):
            sm.role_precheck(self.plan, c2)

    def test_dl85_implicit_and_explicit_website_owner_checked_across_all_managed_dbs(self):
        for use_explicit in (False, True):
            with self.subTest(use_explicit=use_explicit):
                p = plan()
                p['managed_dbs'] = ['alpha', 'main']
                p['roles']['migrator'] = 'migrate'
                p['urls']['migrator'] = 'postgres://migrate:test@pg.invalid/main'
                p['business']['megaui'] = ('app', 'main')
                p['urls']['megaui'] = p['urls']['mega2']
                if use_explicit:
                    p['owner'] = 'webowner'
                c = Catalog()
                c.dbs['alpha'] = dict(c.dbs['main'], db='alpha', direct=['control', 'reader', 'migrate', 'app'])
                c.roles['webowner'] = dict(c.roles['app'], role='webowner', login=False, connlimit=2)
                c.members.append(dict(member='migrate', parent='webowner', admin=False, inherit=True, set_option=False))
                c.acls['alpha'] = [{'schema':'public','nspacl':['app=UC/control'],'relname':None,'relacl':None,'owner':None}]
                c.acls['main'] = [{'schema':'public','nspacl':None,'relname':'repo','relacl':['app=rw/webowner'],'owner':'webowner'}]
                c.default_acls['main'] = [
                    {'role': r, 'schema': 'public', 'objtype': objt, 'acl': [f'web={bits}/{r}'.replace('web=', 'app=')]}
                    for r in ('migrate', 'webowner') for objt, bits in (('r', 'arwd'), ('S', 'rU'))
                ]
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_DIRECT_CONNECT_REQUIRED'):
                    sm.role_precheck(p, c)
                c.dbs['alpha']['direct'].append('webowner')
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_DIRECT_CONNECT_REQUIRED'):
                    sm.role_precheck(p, c)
                c.dbs['main']['direct'].append('webowner')
                res = sm.role_precheck(p, c)
                self.assertIn('webowner', res['control_and_migrator_roles'])
                self.assertEqual(res['external_pg_lock_state']['orig_role_connlimits']['webowner'], 2)

        # Aliasing a configured DSN role as explicit or inferred owner must still require LOGIN
        for infer in (False, True):
            with self.subTest(infer=infer):
                p_alias = plan()
                p_alias['roles']['migrator'] = 'migrate'
                p_alias['business']['megaui'] = ('web_app', 'main')
                p_alias['urls']['megaui'] = 'postgres://web_app:test@pg.invalid/main'
                if not infer:
                    p_alias['owner'] = 'migrate'
                c_alias = Catalog()
                c_alias.roles['web_app'] = dict(c_alias.roles['app'], role='web_app')
                c_alias.roles['migrate']['login'] = False
                c_alias.members.append(dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False))
                c_alias.dbs['main']['direct'].append('web_app')
                if infer:
                    c_alias.acls['main'] = [{'schema': 'public', 'nspacl': None,
                                             'relname': 'repo', 'relacl': None, 'owner': 'migrate'}]
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_LOGIN_REQUIRED'):
                    sm.role_precheck(p_alias, c_alias)

        # Unusable migrate -> webowner membership (inherit=False, set_option=False) must fail closed
        for use_explicit in (False, True):
            for bad_chain in (
                [dict(member='migrate', parent='webowner', admin=False, inherit=False, set_option=False)],
                [dict(member='migrate', parent='mig_grp', admin=False, inherit=False, set_option=False),
                 dict(member='mig_grp', parent='webowner', admin=False, inherit=True, set_option=False)],
                [dict(member='migrate', parent='mig_grp', admin=False, inherit=True, set_option=False),
                 dict(member='mig_grp', parent='webowner', admin=False, inherit=False, set_option=False)],
            ):
                with self.subTest(use_explicit=use_explicit, bad_chain=bad_chain):
                    p_bad = plan()
                    p_bad['managed_dbs'] = ['alpha', 'main']
                    p_bad['roles']['migrator'] = 'migrate'
                    p_bad['business']['megaui'] = ('app', 'main')
                    p_bad['urls']['megaui'] = p_bad['urls']['mega2']
                    if use_explicit:
                        p_bad['owner'] = 'webowner'
                    c_bad = Catalog()
                    c_bad.dbs['alpha'] = dict(c_bad.dbs['main'], db='alpha',
                                              direct=['control', 'reader', 'migrate', 'app', 'webowner'])
                    c_bad.dbs['main']['direct'].append('webowner')
                    c_bad.roles['webowner'] = dict(c_bad.roles['app'], role='webowner', login=False, connlimit=2)
                    c_bad.roles['mig_grp'] = dict(c_bad.roles['app'], role='mig_grp', login=False)
                    c_bad.members.extend(bad_chain)
                    c_bad.acls['alpha'] = [{'schema':'public','nspacl':['app=UC/control'],'relname':None,'relacl':None,'owner':None}]
                    c_bad.acls['main'] = [{'schema':'public','nspacl':None,'relname':'repo','relacl':['app=rw/webowner'],'owner':'webowner'}]
                    with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_OWNER_UNREACHABLE'):
                        sm.role_precheck(p_bad, c_bad)

        # Conservative overlap check still catches non-inheritable managed -> webowner path
        p_ov = plan()
        p_ov['roles']['migrator'] = 'migrate'
        p_ov['business']['megaui'] = ('app', 'main')
        p_ov['urls']['megaui'] = p_ov['urls']['mega2']
        p_ov['owner'] = 'webowner'
        c_ov = Catalog()
        c_ov.roles['webowner'] = dict(c_ov.roles['app'], role='webowner', login=False)
        c_ov.dbs['main']['direct'].append('webowner')
        c_ov.members.extend([
            dict(member='migrate', parent='webowner', admin=False, inherit=True, set_option=False),
            dict(member='app', parent='webowner', admin=False, inherit=False, set_option=False),
        ])
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_ROLE_OVERLAP'):
            sm.role_precheck(p_ov, c_ov)

    def test_dl85_inherited_superuser_owner_is_rejected(self):
        self.catalog.roles['root'] = dict(oid=16399, role='root', superuser=True, inherit=True, login=True,
                                          create_role=True, create_db=True, bypass_rls=False,
                                          signal=True, connlimit=-1)
        self.catalog.acls['main'] = [{'schema':'public', 'nspacl':None, 'relname':'repo', 'relacl':None, 'owner':'root'}]
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SUPERUSER_FORBIDDEN'):
            sm.role_precheck(self.plan, self.catalog)

    def test_dl85_migrator_capacity(self):
        self.catalog.roles['migrate']['connlimit'] = 3
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_MIGRATOR_CONNLIMIT_LOW'):
            sm.role_precheck(self.plan, self.catalog)

        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        p_abs = sm.external_plan(vals, 'megaui')
        for bad_role in ('web_mig', 'init', 'web_app'):
            c_abs = Catalog()
            c_abs.roles['web_app'] = dict(c_abs.roles['app'], role='web_app', oid=16395, connlimit=1)
            c_abs.roles['web_mig'] = dict(c_abs.roles['migrate'], role='web_mig', oid=16396, connlimit=1)
            c_abs.roles['init'] = dict(c_abs.roles['reader'], role='init', oid=16397, create_db=True, connlimit=1)
            c_abs.members.extend([
                dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False),
                dict(member='init', parent='control', admin=False, inherit=False, set_option=True),
            ])
            c_abs.dbs['main']['direct'] = ['control', 'reader', 'migrate', 'init', 'web_mig', 'app']
            c_abs.roles[bad_role]['connlimit'] = 0
            with self.subTest(zero_connlimit_role=bad_role):
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_MIGRATOR_CONNLIMIT_LOW'):
                    sm.role_precheck(p_abs, c_abs, absent_dbs=['web'])

        c_one = Catalog()
        c_one.roles['web_app'] = dict(c_one.roles['app'], role='web_app', oid=16395, connlimit=1)
        c_one.roles['web_mig'] = dict(c_one.roles['migrate'], role='web_mig', oid=16396, connlimit=1)
        c_one.roles['init'] = dict(c_one.roles['reader'], role='init', oid=16397, create_db=True, connlimit=1)
        c_one.members.extend([
            dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False),
            dict(member='init', parent='control', admin=False, inherit=False, set_option=True),
        ])
        c_one.dbs['main']['direct'] = ['control', 'reader', 'migrate', 'init', 'web_mig', 'app']
        res_one = sm.role_precheck(p_abs, c_one, absent_dbs=['web'])
        self.assertEqual(res_one['absent_dbs'], ['web'])
        self.assertEqual(res_one['external_pg_lock_state']['orig_role_connlimits']['web_mig'], 1)
        self.assertEqual(res_one['external_pg_lock_state']['orig_role_connlimits']['init'], 1)
        self.assertEqual(res_one['external_pg_lock_state']['orig_role_connlimits']['web_app'], 1)

    def test_dl85_unrelated_b_isolation_grants_sessions_and_inherited_groups(self):
        c1 = Catalog()
        c1.dbs['B'].update(acl=['control=CTc/control', '=c/control', 'app=C/control'],
                           direct=['control', 'PUBLIC'], active=[], dependencies=[])
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c1)

        c2 = Catalog()
        c2.dbs['B']['active'] = ['app']
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c2)

        c3 = Catalog()
        c3.members.append(dict(member='app', parent='b_grp', admin=False, inherit=True, set_option=False))
        c3.dbs['B'].update(acl=['control=CTc/control', 'b_grp=T/control'], direct=['control', 'PUBLIC'])
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c3)

        c4 = Catalog()
        db_reads = [0]
        def on_db(cat, dsn, db, sql):
            db_reads[0] += 1
            if db_reads[0] == 2:
                cat.dbs['B']['active'] = ['app']
        c4.hooks['DB'] = on_db
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c4)

    def test_dl85_catalog_reread_and_harmless_session_churn(self):
        c_churn = Catalog()
        db_reads = [0]
        def harmless_churn(cat, dsn, db, sql):
            db_reads[0] += 1
            if db_reads[0] == 2:
                cat.dbs['B']['active'] = ['b_app']
                cat.dbs['main']['active'] = ['app']
        c_churn.hooks['DB'] = harmless_churn
        res = sm.role_precheck(self.plan, c_churn)
        self.assertEqual(res['managed_roles'], ['app'])

        c_pg_acl = Catalog()
        acl_reads = [0]
        def mutate_pg_acl(cat, dsn, db, sql):
            acl_reads[0] += 1
            if acl_reads[0] == 2:
                cat.dbs['postgres']['acl'] = ['control=CTc/control']
        c_pg_acl.hooks['DB'] = mutate_pg_acl
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_CHANGED'):
            sm.role_precheck(self.plan, c_pg_acl)

        c_table_acl = Catalog()
        c_table_acl.acls['main'] = [{'schema':'public','nspacl':None,'relname':'repo','relacl':['app=r/control'],'owner':'control'}]
        def mutate_relacl(cat, dsn, db, sql):
            cat.acls['main'] = [{'schema':'public','nspacl':None,'relname':'repo','relacl':['app=rw/control'],'owner':'control'}]
        c_table_acl.hooks['CREATE'] = mutate_relacl
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_CHANGED'):
            sm.role_precheck(self.plan, c_table_acl)

    def test_dl85_verify_external_wiring_and_preimage_preservation(self):
        vals = external_values()
        cat = Catalog()
        def fake_pg_read(url, db, sql, params=()):
            if sql == 'SELECT current_database()':
                return [{'current_database': db}]
            return cat(url, db, sql, params)
        with patch.object(sm, 'pg_read', side_effect=fake_pg_read), \
             patch.object(sm, 'publish', side_effect=AssertionError('must not publish')):
            verified = sm.verify_external(vals)
        self.assertEqual(verified['external_pg_lock_state']['orig_managed_db_acl'], {'main':['snapshot']})
        self.assertEqual(verified['role_precheck']['statements'],
                         ['REVOKE CONNECT ON DATABASE "main" FROM PUBLIC, "app"'])

        bad = Catalog()
        bad.roles['control']['create_role'] = False
        def bad_pg_read(url, db, sql, params=()):
            if sql == 'SELECT current_database()':
                return [{'current_database': db}]
            return bad(url, db, sql, params)
        with patch.object(sm, 'pg_read', side_effect=bad_pg_read), \
             patch.object(sm, 'publish', side_effect=AssertionError('must not publish')):
            with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CREATEROLE_REQUIRED'):
                sm.verify_external(vals)

    def test_dl85_unrelated_b_shared_parent_single_and_multihop_and_independent(self):
        # Single-hop shared parent group: app -> shared <- b_app
        c1 = Catalog()
        c1.roles['b_app'] = dict(c1.roles['app'], role='b_app')
        c1.roles['shared'] = dict(c1.roles['app'], role='shared', login=False)
        c1.members.extend(dict(member=r, parent='shared', admin=False, inherit=True, set_option=False) for r in ('app', 'b_app'))
        c1.dbs['B'].update(owner='b_app', direct=['b_app'], active=['b_app'],
                           acl=['b_app=CTc/b_app'], grantees=['b_app'], dependencies=[])
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c1)

        # Single-hop shared parent appearing only on second DB read
        c1_drift = Catalog()
        c1_drift.roles['b_app'] = dict(c1_drift.roles['app'], role='b_app')
        c1_drift.roles['shared'] = dict(c1_drift.roles['app'], role='shared', login=False)
        c1_drift.members.extend(dict(member=r, parent='shared', admin=False, inherit=True, set_option=False) for r in ('app', 'b_app'))
        db_reads = [0]
        def on_db_shared(cat, dsn, db, sql):
            db_reads[0] += 1
            if db_reads[0] == 2:
                cat.dbs['B']['active'] = ['b_app']
        c1_drift.hooks['DB'] = on_db_shared
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c1_drift)

        # Multi-hop shared parent group across every B link field: app -> g1 -> shared <- g2 <- b_app
        for key in ('owner', 'direct', 'grantees', 'active', 'dependencies'):
            with self.subTest(key=key):
                c2 = Catalog()
                c2.roles['b_app'] = dict(c2.roles['app'], role='b_app')
                for grp in ('g1', 'g2', 'shared'):
                    c2.roles[grp] = dict(c2.roles['app'], role=grp, login=False)
                c2.members.extend([
                    dict(member='app', parent='g1', admin=False, inherit=True, set_option=False),
                    dict(member='g1', parent='shared', admin=False, inherit=True, set_option=False),
                    dict(member='b_app', parent='g2', admin=False, inherit=True, set_option=False),
                    dict(member='g2', parent='shared', admin=False, inherit=True, set_option=False),
                ])
                c2.dbs['B'].update(owner='control', direct=[], grantees=[], active=[], dependencies=[], acl=[])
                c2.dbs['B'][key] = 'b_app' if key == 'owner' else ['b_app']
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
                    sm.role_precheck(self.plan, c2)

        # Genuinely independent B login with its own parent group and admin edge on control
        c_indep = Catalog()
        c_indep.roles['b_app'] = dict(c_indep.roles['app'], role='b_app')
        c_indep.roles['app_grp'] = dict(c_indep.roles['app'], role='app_grp', login=False)
        c_indep.roles['b_grp'] = dict(c_indep.roles['app'], role='b_grp', login=False)
        c_indep.members.extend([
            dict(member='app', parent='app_grp', admin=False, inherit=True, set_option=False),
            dict(member='b_app', parent='b_grp', admin=False, inherit=True, set_option=False),
        ])
        c_indep.dbs['B'].update(owner='b_app', direct=['b_app'], active=['b_app'],
                                acl=['b_app=CTc/b_app'], grantees=['b_app'], dependencies=['b_app'])
        res = sm.role_precheck(self.plan, c_indep)
        self.assertEqual(res['managed_roles'], ['app'])

    def test_dl85_custom_template_dbs_connectable_and_closed(self):
        where = sm.DB_SQL.split('FROM pg_catalog.pg_database', 1)[1]
        self.assertNotIn('template0', where)
        self.assertNotIn('template1', where)
        self.assertNotIn('datistemplate', where)
        self.assertNotIn('datallowconn', where)

        # Connectable custom template with direct app CONNECT and active session
        c_conn = Catalog()
        c_conn.dbs['B'].update(datistemplate=True, datallowconn=True,
                               direct=['control', 'app'], active=['app'],
                               acl=['control=CTc/control', 'app=c/control'])
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_conn)

        # Closed custom template (datallowconn=False, active=[]) with owner/dependency/ACL link
        for patch_b in (
            dict(owner='app', dependencies=['app'], acl=[]),
            dict(owner='control', dependencies=[], acl=['app=C/control']),
        ):
            with self.subTest(patch_b=patch_b):
                c_closed = Catalog()
                c_closed.dbs['B'].update(datistemplate=True, datallowconn=False,
                                         direct=[], active=[], **patch_b)
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
                    sm.role_precheck(self.plan, c_closed)

        # Closed custom template appearing on second DB read
        c_drift = Catalog()
        db_reads = [0]
        def on_db_tpl(cat, dsn, db, sql):
            db_reads[0] += 1
            if db_reads[0] == 2:
                cat.dbs['B'].update(datistemplate=True, datallowconn=False, active=[], owner='app')
        c_drift.hooks['DB'] = on_db_tpl
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_drift)

        # template0 is included in DB_SQL scan: clean closed template0 passes, managed links fail
        c_t0_ok = Catalog()
        c_t0_ok.dbs['template0'] = dict(db='template0', owner='control', acl=[], settings=[],
                                        direct=[], active=[], dependencies=[],
                                        datistemplate=True, datallowconn=False)
        res = sm.role_precheck(self.plan, c_t0_ok)
        self.assertEqual(res['managed_roles'], ['app'])

        c_t0_owner = Catalog()
        c_t0_owner.dbs['template0'] = dict(db='template0', owner='app', acl=[], settings=[],
                                           direct=[], active=[], dependencies=[],
                                           datistemplate=True, datallowconn=False)
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_t0_owner)

        c_t0_active = Catalog()
        c_t0_active.dbs['template0'] = dict(db='template0', owner='app', acl=[], settings=[],
                                            direct=['app'], active=['app'], dependencies=[],
                                            datistemplate=True, datallowconn=True)
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_t0_active)

        c_t0_late = Catalog()
        c_t0_late.dbs['template0'] = dict(db='template0', owner='control', acl=[], settings=[],
                                          direct=[], active=[], dependencies=[],
                                          datistemplate=True, datallowconn=False)
        t0_reads = [0]
        def on_db_t0(cat, dsn, db, sql):
            t0_reads[0] += 1
            if t0_reads[0] == 2:
                cat.dbs['template0']['active'] = ['app']
        c_t0_late.hooks['DB'] = on_db_t0
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_t0_late)

        # template1 is likewise included in DB_SQL scan: clean template1 passes, managed links fail
        c_t1_ok = Catalog()
        c_t1_ok.dbs['template1'] = dict(db='template1', owner='control', acl=[], settings=[],
                                        direct=[], active=[], dependencies=[],
                                        datistemplate=True, datallowconn=True)
        self.assertEqual(sm.role_precheck(self.plan, c_t1_ok)['managed_roles'], ['app'])

        c_t1_owner = Catalog()
        c_t1_owner.dbs['template1'] = dict(db='template1', owner='app', acl=[], settings=[],
                                           direct=[], active=[], dependencies=[],
                                           datistemplate=True, datallowconn=True)
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_t1_owner)

        c_t1_active = Catalog()
        c_t1_active.dbs['template1'] = dict(db='template1', owner='control', acl=[], settings=[],
                                            direct=[], active=['app'], dependencies=[],
                                            datistemplate=True, datallowconn=True)
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_t1_active)

    def test_dl85_b_isolation_admin_inherit_and_shared_parent(self):
        self.assertIn('pg_has_role', sm.MEMBER_SQL)
        self.assertIn('inherit', sm.MEMBER_SQL)

        # control -> shared (admin=True) with app -> shared must fail even when admin=True
        for extra in ({'inherit': True, 'set_option': False}, {'inherit': False, 'set_option': False}):
            with self.subTest(shared_extra=extra):
                c = Catalog()
                c.roles['shared'] = dict(c.roles['app'], role='shared', login=False)
                edge = dict(member='control', parent='shared', admin=True, **extra)
                c.members.extend([dict(member='app', parent='shared', admin=False, inherit=True, set_option=False), edge])
                c.dbs['B'].update(owner='control', active=['control'], direct=['control'])
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
                    sm.role_precheck(self.plan, c)

        # Ambiguous or inheritable control -> app edge must fail closed (both unconditionally and in _effective_b_roles)
        for extra in ({}, {'inherit': None, 'set_option': False}, {'inherit': True, 'set_option': False}):
            with self.subTest(app_extra=extra):
                c = Catalog()
                c.members = [dict(member='control', parent='app', admin=True, **extra)]
                self.assertIn('app', sm._effective_b_roles({'control'}, c.members, 'control', {'app'}))
                c.dbs['B'].update(owner='control', active=['control'], direct=['control'])
                expected = ('EXTERNAL_PG_ADMIN_INHERIT_FORBIDDEN'
                            if extra.get('inherit') is True and 'set_option' in extra
                            else 'EXTERNAL_PG_CATALOG_UNREADABLE')
                with self.assertRaisesRegex(sm.Refusal, expected):
                    sm.role_precheck(self.plan, c)

        # Explicit administration-only grant (admin=True, inherit=False) on managed role passes
        c_ok = Catalog()
        c_ok.dbs['B'].update(owner='control', active=['control'], direct=['control'])
        res = sm.role_precheck(self.plan, c_ok)
        self.assertEqual(res['managed_roles'], ['app'])

        # Claude R11 P2-2: PG 16+ createrole_self_grant='set' adds an extra (admin=False, inherit=False, set_option=True)
        # row alongside admin=True; when admin owns/accesses B, non-inheriting edges must not trigger false SHARED_ROLE.
        c_pg16 = Catalog()
        c_pg16.members.append(dict(member='control', parent='app', admin=False, inherit=False, set_option=True))
        c_pg16.dbs['B'].update(owner='control', active=['control'], direct=['control'])
        res_pg16 = sm.role_precheck(self.plan, c_pg16)
        self.assertEqual(res_pg16['managed_roles'], ['app'])

    def test_dl85_non_prebuilt_absent_website_db_precheck_and_snapshot(self):
        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        cat = Catalog()
        cat.roles['web_app'] = dict(cat.roles['app'], role='web_app')
        cat.roles['web_mig'] = dict(cat.roles['migrate'], role='web_mig')
        cat.roles['init'] = dict(cat.roles['reader'], role='init')
        cat.members.append(dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False))
        cat.members.append(dict(member='init', parent='control', admin=False, inherit=False, set_option=True))
        cat.dbs['main']['direct'] = ['control', 'reader', 'migrate', 'init', 'web_mig', 'app']

        def fake_pg_read(dsn, db, sql, params=()):
            if sql == 'SELECT current_database()':
                if db == 'web':
                    raise sm.Refusal('PROBE_FAILED')
                return [{'current_database': db}]
            if 'pg_database WHERE datname = ANY' in sql:
                self.assertEqual(db, 'postgres')
                self.assertEqual(params, (['web'],))
                return []
            self.assertNotEqual(db, 'web')
            return cat(dsn, db, sql, params)

        with patch.object(sm, 'pg_read', side_effect=fake_pg_read), \
             patch.object(sm, 'publish', side_effect=AssertionError('must not publish')):
            verified = sm.verify_external(vals)
        self.assertEqual(verified['role_precheck']['absent_dbs'], ['web'])
        self.assertEqual(verified['external_pg_lock_state']['absent_dbs'], ['web'])
        self.assertEqual(verified['external_pg_lock_state']['orig_managed_db_acl'], {'main': ['snapshot']})
        self.assertEqual(verified['role_precheck']['statements'],
                         ['REVOKE CONNECT ON DATABASE "main" FROM PUBLIC, "app", "web_app"'])

        # Role / B-isolation / existing-DB failures still fire while website DB is absent
        cat_bad = copy.deepcopy(cat)
        cat_bad.dbs['B']['active'] = ['web_app']
        def bad_b_pg_read(dsn, db, sql, params=()):
            if sql == 'SELECT current_database()':
                if db == 'web':
                    raise sm.Refusal('PROBE_FAILED')
                return [{'current_database': db}]
            if 'pg_database WHERE datname = ANY' in sql:
                return []
            return cat_bad(dsn, db, sql, params)
        with patch.object(sm, 'pg_read', side_effect=bad_b_pg_read):
            with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
                sm.verify_external(vals)

        # Raced creation of web DB between check_business and role_precheck fails closed
        cat_raced = copy.deepcopy(cat)
        cat_raced.dbs['web'] = dict(cat.dbs['main'], db='web')
        def raced_pg_read(dsn, db, sql, params=()):
            if sql == 'SELECT current_database()':
                if db == 'web':
                    raise sm.Refusal('PROBE_FAILED')
                return [{'current_database': db}]
            if 'pg_database WHERE datname = ANY' in sql:
                return []
            return cat_raced(dsn, db, sql, params)
        with patch.object(sm, 'pg_read', side_effect=raced_pg_read):
            with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_CHANGED'):
                sm.verify_external(vals)

        # Prebuilt=True with absent website DB still refuses
        prebuilt_vals = dict(vals, **{'database.external_prebuilt': True})
        del prebuilt_vals['database.external_db_init_admin_url']
        with patch.object(sm, 'pg_read', side_effect=fake_pg_read):
            with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_BUSINESS_UNREACHABLE'):
                sm.verify_external(prebuilt_vals)

    def test_dl85_postgres_acl_mutation_during_late_reread(self):
        c = Catalog()
        acl_reads = [0]
        def mutate_pg_during_acl_reread(cat, dsn, db, sql):
            acl_reads[0] += 1
            if acl_reads[0] == 2:
                cat.dbs['postgres']['acl'] = ['control=CTc/control']
        c.hooks['ACL'] = mutate_pg_during_acl_reread
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_CHANGED'):
            sm.role_precheck(self.plan, c)

    def test_dl85_malformed_catalog_rows_fail_closed(self):
        base_db = {'db': 'main', 'db_oid': 16384, 'owner': 'control', 'acl': None, 'datallowconn': True, 'settings': [],
                   'public_connect': False, 'direct_oids': [16385, 16386, 16387, 16390],
                   'grantee_oids': [16385, 16386, 16387, 16390], 'active': [], 'dependencies': []}
        cases = (
            ('ROLE_SQL', lambda dsn, db, sql: [{}]),
            ('ROLE_SQL', lambda dsn, db, sql: 'not-a-list'),
            ('ROLE_SQL', lambda dsn, db, sql: [
                {'oid': _BASE_OIDS[r], 'role': r, 'superuser': False, 'inherit': 'yes' if r == 'app' else True,
                 'login': True, 'create_role': r == 'control', 'create_db': True, 'bypass_rls': False,
                 'signal': r == 'control', 'connlimit': 4}
                for r in ('app', 'control', 'reader', 'migrate')
            ]),
            ('ROLE_SQL', lambda dsn, db, sql: [
                {'oid': _BASE_OIDS[r], 'role': r, 'superuser': False, 'inherit': True,
                 'login': True, 'create_role': r == 'control', 'create_db': True,
                 'bypass_rls': 'no' if r == 'app' else False, 'signal': r == 'control', 'connlimit': 4}
                for r in ('app', 'control', 'reader', 'migrate')
            ]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'member': 'control'}]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'member': 'control', 'parent': 'app', 'admin': True,
                                                  'direct_inherit': False, 'direct_set': False,
                                                  'inherit': False, 'set_option': False}]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'grantor_oid': 0, 'member': 'control', 'parent': 'app', 'admin': True,
                                                  'direct_inherit': False, 'direct_set': False,
                                                  'inherit': False, 'set_option': False}]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'grantor_oid': '16385', 'member': 'control', 'parent': 'app', 'admin': True,
                                                  'direct_inherit': False, 'direct_set': False,
                                                  'inherit': False, 'set_option': False}]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'grantor_oid': True, 'member': 'control', 'parent': 'app', 'admin': True,
                                                  'direct_inherit': False, 'direct_set': False,
                                                  'inherit': False, 'set_option': False}]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'grantor_oid': 16385, 'member': 'control', 'parent': 'app', 'admin': True,
                                                  'direct_set': False, 'inherit': False, 'set_option': False}]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'grantor_oid': 16385, 'member': 'control', 'parent': 'app', 'admin': True,
                                                  'direct_inherit': 'false', 'direct_set': False,
                                                  'inherit': False, 'set_option': False}]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'grantor_oid': 16385, 'member': 'control', 'parent': 'app', 'admin': True,
                                                  'direct_inherit': False, 'inherit': False, 'set_option': False}]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'grantor_oid': 16385, 'member': 'control', 'parent': 'app', 'admin': True,
                                                  'direct_inherit': False, 'direct_set': 1,
                                                  'inherit': False, 'set_option': False}]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'grantor_oid': 16385, 'member': 'control', 'parent': 'app', 'admin': True, 'inherit': False}]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'grantor_oid': 16385, 'member': 'control', 'parent': 'app', 'admin': True, 'set_option': False}]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'grantor_oid': 16385, 'member': 'control', 'parent': 'app', 'inherit': False, 'set_option': False}]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'grantor_oid': 16385, 'member': 'control', 'parent': 'app', 'admin': True,
                                                  'direct_inherit': False, 'direct_set': True, 'inherit': False, 'set_option': 'true'}]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'grantor_oid': 16385, 'member': 'control', 'parent': 'app', 'admin': True,
                                                  'direct_inherit': False, 'direct_set': False, 'inherit': 1, 'set_option': False}]),
            ('MEMBER_SQL', lambda dsn, db, sql: [{'grantor_oid': 16385, 'member': 'control', 'parent': 'app', 'admin': None,
                                                  'direct_inherit': False, 'direct_set': False, 'inherit': False, 'set_option': False}]),
            ('DB_SQL', lambda dsn, db, sql: [{k: v for k, v in base_db.items() if k != 'db_oid'}]),
            ('DB_SQL', lambda dsn, db, sql: [dict(base_db, db_oid='16384')]),
            ('DB_SQL', lambda dsn, db, sql: [dict(base_db, db_oid=0)]),
            ('DB_SQL', lambda dsn, db, sql: [dict(base_db, db_oid=True)]),
            ('DB_SQL', lambda dsn, db, sql: [{k: v for k, v in base_db.items() if k != 'datallowconn'}]),
            ('DB_SQL', lambda dsn, db, sql: [dict(base_db, datallowconn='true')]),
            ('DB_SQL', lambda dsn, db, sql: [dict(base_db, datallowconn=1)]),
            ('DB_SQL', lambda dsn, db, sql: [{'db': 'main'}]),
            ('DB_SQL', lambda dsn, db, sql: [dict(base_db, public_connect='false')]),
            ('DB_SQL', lambda dsn, db, sql: [dict(base_db, direct_oids='bad')]),
            ('DB_SQL', lambda dsn, db, sql: [dict(base_db, direct_oids=[0])]),
            ('DB_SQL', lambda dsn, db, sql: [dict(base_db, grantee_oids=['16385'])]),
            ('ACL_SQL', lambda dsn, db, sql: [{'schema': 'public'}]),
            ('ACL_SQL', lambda dsn, db, sql: [{'schema': 'public', 'nspacl': None,
                                              'relname': None, 'relacl': None, 'owner': None}]),
            ('ACL_SQL', lambda dsn, db, sql: [{'schema': 'public', 'nspowner': '16385', 'nspacl': None,
                                              'relname': None, 'relacl': None, 'owner': None}]),
            ('ACL_SQL', lambda dsn, db, sql: [{'schema': 'public', 'nspowner': 0, 'nspacl': None,
                                              'relname': None, 'relacl': None, 'owner': None}]),
            ('ACL_SQL', lambda dsn, db, sql: [{'schema': 'public', 'nspowner': True, 'nspacl': None,
                                              'relname': None, 'relacl': None, 'owner': None}]),
            ('ACL_SQL', lambda dsn, db, sql: [{'schema': 'public', 'nspowner': 16385, 'nspacl': 42,
                                              'relname': None, 'relacl': None, 'owner': None}]),
            ('ACL_SQL', lambda dsn, db, sql: [{'schema': 'public', 'nspowner': 16385, 'nspacl': 'app=UC/control',
                                              'relname': None, 'relacl': None, 'owner': None}]),
            ('ACL_SQL', lambda dsn, db, sql: [{'schema': 'public', 'nspowner': 16385, 'nspacl': {'app': 'UC'},
                                              'relname': None, 'relacl': None, 'owner': None}]),
            ('ACL_SQL', lambda dsn, db, sql: [{'schema': 'public', 'nspowner': 16385, 'nspacl': None,
                                              'relname': None, 'relacl': 42, 'owner': None}]),
            ('DEFAULT_ACL_SQL', lambda dsn, db, sql: [{}]),
            ('DEFAULT_ACL_SQL', lambda dsn, db, sql: [{'role': 'migrate', 'schema': 'public',
                                                      'objtype': 'r', 'acl': 42}]),
            ('DEFAULT_ACL_SQL', lambda dsn, db, sql: [{'role': 'migrate', 'schema': 'public',
                                                      'objtype': 1, 'acl': ['app=arwd/migrate']}]),
            ('CREATE_SQL', lambda dsn, db, sql: [{}]),
            ('SCHEMA_PRIVS_SQL', lambda dsn, db, sql: []),
            ('SCHEMA_PRIVS_SQL', lambda dsn, db, sql: [{'role': 'app', 'has_usage': 'yes', 'has_create': True}]),
            ('SCHEMA_PRIVS_SQL', lambda dsn, db, sql: [{'role': 'app', 'has_usage': True}]),
        )
        p_web = plan()
        p_web['roles']['migrator'] = 'migrate'
        p_web['urls']['migrator'] = 'postgres://migrate:test@pg.invalid/main'
        p_web['business']['megaui'] = ('app', 'main')
        p_web['urls']['megaui'] = p_web['urls']['mega2']
        for target_sql, bad_fn in cases:
            with self.subTest(target_sql=target_sql):
                c = Catalog()
                c.default_acls['main'] = [
                    {'role': 'migrate', 'schema': 'public', 'objtype': 'r', 'acl': ['app=arwd/migrate']},
                    {'role': 'migrate', 'schema': 'public', 'objtype': 'S', 'acl': ['app=rU/migrate']},
                ]
                def read_bad(dsn, db, sql, params=(), _t=target_sql, _fn=bad_fn, _c=c):
                    if _t == 'ROLE_SQL' and 'pg_roles' in sql and 'has_usage' not in sql:
                        return _fn(dsn, db, sql)
                    if _t == 'MEMBER_SQL' and 'pg_auth_members' in sql:
                        return _fn(dsn, db, sql)
                    if _t == 'DB_SQL' and 'pg_database' in sql:
                        return _fn(dsn, db, sql)
                    if _t == 'DEFAULT_ACL_SQL' and 'pg_default_acl' in sql:
                        return _fn(dsn, db, sql)
                    if _t == 'ACL_SQL' and 'pg_namespace' in sql and 'pg_default_acl' not in sql:
                        return _fn(dsn, db, sql)
                    if _t == 'SCHEMA_PRIVS_SQL' and 'has_usage' in sql and 'has_create' in sql:
                        return _fn(dsn, db, sql)
                    if _t == 'CREATE_SQL' and 'has_schema_privilege' in sql and 'has_usage' not in sql:
                        return _fn(dsn, db, sql)
                    return _c(dsn, db, sql, params)
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_UNREADABLE'):
                    sm.role_precheck(p_web if target_sql == 'SCHEMA_PRIVS_SQL' else self.plan, read_bad)

    def test_dl85_late_membership_mutation_during_acl_reread(self):
        c = Catalog()
        c.roles['b_app'] = dict(c.roles['app'], role='b_app')
        c.roles['shared'] = dict(c.roles['app'], role='shared', login=False)
        c.dbs['B'].update(owner='b_app', direct=['b_app'], acl=['b_app=CTc/b_app'])
        c.members.append(dict(member='app', parent='shared', admin=False, inherit=True, set_option=False))
        def late(cat, dsn, db, sql):
            if cat.calls.count((db, sql)) == 2:
                cat.members.append(dict(member='b_app', parent='shared', admin=False, inherit=True, set_option=False))
        c.hooks['ACL'] = late
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_CHANGED|EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c)

        # Late non-B membership drift during 2nd ACL read must also be caught
        c_other = Catalog()
        c_other.roles['extra_grp'] = dict(c_other.roles['app'], role='extra_grp', login=False)
        def late_non_b(cat, dsn, db, sql):
            if cat.calls.count((db, sql)) == 2:
                cat.members.append(dict(member='reader', parent='extra_grp', admin=False, inherit=True, set_option=False))
        c_other.hooks['ACL'] = late_non_b
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_CHANGED'):
            sm.role_precheck(self.plan, c_other)

    def test_dl85_admin_inherit_disabled_required_even_with_independent_b(self):
        for extra, expected in (
            ({'inherit': True, 'set_option': False}, 'EXTERNAL_PG_ADMIN_INHERIT_FORBIDDEN'),
            ({'inherit': None, 'set_option': False}, 'EXTERNAL_PG_CATALOG_UNREADABLE'),
            ({}, 'EXTERNAL_PG_CATALOG_UNREADABLE'),
        ):
            with self.subTest(extra=extra):
                c = Catalog()
                c.roles['b_app'] = dict(c.roles['app'], role='b_app')
                c.dbs['B'].update(owner='b_app', direct=['b_app'], acl=['b_app=CTc/b_app'])
                c.members = [dict(member='control', parent='app', admin=True, **extra)]
                with self.assertRaisesRegex(sm.Refusal, expected):
                    sm.role_precheck(self.plan, c)

    def test_dl85_empty_acl_preimage_refused(self):
        c = Catalog()
        c.acls['main'] = []
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_PUBLIC_SCHEMA_REQUIRED'):
            sm.role_precheck(self.plan, c)

        c_no_public = Catalog()
        c_no_public.acls['main'] = [{'schema': 'custom', 'nspacl': None, 'relname': None, 'relacl': None, 'owner': None}]
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_PUBLIC_SCHEMA_REQUIRED'):
            sm.role_precheck(self.plan, c_no_public)

    def test_dl85_member_sql_total_order_and_canonical_compare(self):
        self.assertIn('grantor::bigint AS grantor_oid', sm.MEMBER_SQL)
        self.assertIn('direct_inherit', sm.MEMBER_SQL)
        self.assertIn('direct_set', sm.MEMBER_SQL)
        self.assertIn('inherit_option', sm.MEMBER_SQL)
        self.assertIn('set_option', sm.MEMBER_SQL)
        self.assertIn('ORDER BY 1, 2, 3, 4, 5, 6, 7, 8', sm.MEMBER_SQL)
        c = Catalog()
        c.roles['grp'] = dict(c.roles['app'], role='grp', login=False)
        edge1 = dict(grantor_oid=16385, member='control', parent='app', admin=True,
                     direct_inherit=False, direct_set=False, inherit=False, set_option=False)
        edge2 = dict(grantor_oid=16385, member='app', parent='grp', admin=False,
                     direct_inherit=True, direct_set=False, inherit=True, set_option=False)
        c.members = [edge1, edge2]
        mem_reads = [0]
        def flip_order(cat, dsn, db, sql):
            mem_reads[0] += 1
            if mem_reads[0] == 2:
                cat.members = [edge2, edge1]
        c.hooks['MEMBER'] = flip_order
        res = sm.role_precheck(self.plan, c)
        self.assertEqual(res['managed_roles'], ['app'])
        self.assertEqual(res['external_pg_lock_state']['orig_role_memberships'], [edge2, edge1])

        # Codex R16 P2-1: grantor-only change between samples (identical roles & options) must refuse
        c_grantor_drift = Catalog()
        c_grantor_drift.roles['g2'] = dict(c_grantor_drift.roles['control'], role='g2', oid=16399, create_role=True)
        c_grantor_drift.roles['grp'] = dict(c_grantor_drift.roles['app'], role='grp', login=False)
        e_g1 = dict(grantor_oid=16385, member='app', parent='grp', admin=False,
                    direct_inherit=True, direct_set=True, inherit=True, set_option=True)
        e_g2 = dict(grantor_oid=16399, member='app', parent='grp', admin=False,
                    direct_inherit=True, direct_set=True, inherit=True, set_option=True)
        c_grantor_drift.members = [edge1, e_g1]
        g_reads = [0]
        def swap_grantor(cat, dsn, db, sql):
            g_reads[0] += 1
            if g_reads[0] == 2:
                cat.members = [edge1, e_g2]
        c_grantor_drift.hooks['MEMBER'] = swap_grantor
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            sm.role_precheck(self.plan, c_grantor_drift)

        # Codex R16 P2-1: direct_inherit / direct_set drift masked by alternative inheritance path (inherit=True unchanged)
        c_masked = Catalog()
        c_masked.roles['x_grp'] = dict(c_masked.roles['app'], role='x_grp', login=False)
        c_masked.roles['grp'] = dict(c_masked.roles['app'], role='grp', login=False)
        via1 = dict(grantor_oid=16385, member='app', parent='x_grp', admin=False,
                    direct_inherit=True, direct_set=False, inherit=True, set_option=False)
        via2 = dict(grantor_oid=16385, member='x_grp', parent='grp', admin=False,
                    direct_inherit=True, direct_set=False, inherit=True, set_option=False)
        dir_a = dict(grantor_oid=16385, member='app', parent='grp', admin=False,
                     direct_inherit=True, direct_set=True, inherit=True, set_option=True)
        dir_b = dict(grantor_oid=16385, member='app', parent='grp', admin=False,
                     direct_inherit=False, direct_set=True, inherit=True, set_option=True)
        c_masked.members = [edge1, via1, via2, dir_a]
        m_reads = [0]
        def flip_direct_opt(cat, dsn, db, sql):
            m_reads[0] += 1
            if m_reads[0] == 2:
                cat.members = [edge1, via1, via2, dir_b]
        c_masked.hooks['MEMBER'] = flip_direct_opt
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            sm.role_precheck(self.plan, c_masked)

        # Retained preimage preserves both direct_inherit=False and effective inherit=True
        c_keep = Catalog()
        c_keep.roles['x_grp'] = dict(c_keep.roles['app'], role='x_grp', login=False)
        c_keep.roles['grp'] = dict(c_keep.roles['app'], role='grp', login=False)
        c_keep.members = [edge1, via1, via2, dir_b]
        kept = sm.role_precheck(self.plan, c_keep)['external_pg_lock_state']['orig_role_memberships']
        self.assertIn(dir_b, kept)

    def test_dl85_b_isolation_idle_login_with_connect_via_group(self):
        # Idle login b_app inherits CONNECT on B via b_access and shares parent group with app
        c = Catalog()
        for r in ('b_app', 'b_access', 'shared'):
            c.roles[r] = dict(c.roles['app'], role=r, login=(r == 'b_app'))
        for member, parent in [('app', 'shared'), ('b_app', 'shared'), ('b_app', 'b_access')]:
            c.members.append(dict(member=member, parent=parent, admin=False, inherit=True, set_option=False))
        c.dbs['B'].update(owner='control', acl=['control=CTc/control', 'b_access=c/control'],
                          direct=['control', 'b_access'], grantees=['control', 'b_access'],
                          active=[], dependencies=[])
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c)

        # Multi-hop downward group grant (b_app -> b_sub -> b_access) with idle b_app
        c_multi = Catalog()
        for r in ('b_app', 'b_sub', 'b_access', 'shared'):
            c_multi.roles[r] = dict(c_multi.roles['app'], role=r, login=(r == 'b_app'))
        for member, parent in [('app', 'shared'), ('b_app', 'shared'),
                               ('b_app', 'b_sub'), ('b_sub', 'b_access')]:
            c_multi.members.append(dict(member=member, parent=parent, admin=False, inherit=True, set_option=False))
        c_multi.dbs['B'].update(owner='control', acl=['control=CTc/control', 'b_access=c/control'],
                                direct=['control', 'b_access'], grantees=['control', 'b_access'],
                                active=[], dependencies=[])
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_multi)

        # Second-sample drift: group CONNECT on B appears only on the 2nd DB read
        c_drift_db = Catalog()
        for r in ('b_app', 'b_access', 'shared'):
            c_drift_db.roles[r] = dict(c_drift_db.roles['app'], role=r, login=(r == 'b_app'))
        for member, parent in [('app', 'shared'), ('b_app', 'shared'), ('b_app', 'b_access')]:
            c_drift_db.members.append(dict(member=member, parent=parent, admin=False, inherit=True, set_option=False))
        db_reads = [0]
        def on_db_grant(cat, dsn, db, sql):
            db_reads[0] += 1
            if db_reads[0] == 2:
                cat.dbs['B'].update(owner='control', acl=['control=CTc/control', 'b_access=c/control'],
                                    direct=['control', 'b_access'], grantees=['control', 'b_access'],
                                    active=[], dependencies=[])
        c_drift_db.hooks['DB'] = on_db_grant
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_drift_db)

        # Second-sample drift: b_app joins b_access only on the 2nd MEMBER read
        c_drift_mem = Catalog()
        for r in ('b_app', 'b_access', 'shared'):
            c_drift_mem.roles[r] = dict(c_drift_mem.roles['app'], role=r, login=(r == 'b_app'))
        for member, parent in [('app', 'shared'), ('b_app', 'shared')]:
            c_drift_mem.members.append(dict(member=member, parent=parent, admin=False, inherit=True, set_option=False))
        c_drift_mem.dbs['B'].update(owner='control', acl=['control=CTc/control', 'b_access=c/control'],
                                    direct=['control', 'b_access'], grantees=['control', 'b_access'],
                                    active=[], dependencies=[])
        mem_reads = [0]
        def on_mem_grant(cat, dsn, db, sql):
            mem_reads[0] += 1
            if mem_reads[0] == 2:
                cat.members.append(dict(member='b_app', parent='b_access', admin=False, inherit=True, set_option=False))
        c_drift_mem.hooks['MEMBER'] = on_mem_grant
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_drift_mem)

        # Independent group grant on B with admin-only control -> app edge still passes
        c_ok = Catalog()
        for r in ('b_app', 'b_access'):
            c_ok.roles[r] = dict(c_ok.roles['app'], role=r, login=(r == 'b_app'))
        c_ok.members.append(dict(member='b_app', parent='b_access', admin=False, inherit=True, set_option=False))
        c_ok.members.append(dict(member='control', parent='b_access', admin=True, inherit=False, set_option=False))
        c_ok.dbs['B'].update(owner='control', acl=['control=CTc/control', 'b_access=c/control'],
                             direct=['control', 'b_access'], grantees=['control', 'b_access'],
                             active=[], dependencies=[])
        res_ok = sm.role_precheck(self.plan, c_ok)
        self.assertEqual(res_ok['managed_roles'], ['app'])

    def test_dl85_role_catalog_reread_consistency(self):
        mutations = (
            ('app', 'superuser', True),
            ('control', 'create_role', False),
            ('migrate', 'connlimit', 3),
        )
        for role, field, new_val in mutations:
            with self.subTest(role=role, field=field, new_val=new_val):
                c = Catalog()
                role_reads = [0]
                def mutate_role(cat, dsn, db, sql, _r=role, _f=field, _v=new_val, _reads=role_reads):
                    _reads[0] += 1
                    if _reads[0] == 2:
                        cat.roles[_r][_f] = _v
                c.hooks['ROLE'] = mutate_role
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_CHANGED'):
                    sm.role_precheck(self.plan, c)

    def test_dl85_website_owner_requires_usable_membership(self):
        p = plan()
        p['roles']['migrator'] = 'migrate'
        p['urls']['migrator'] = 'postgres://migrate:test@pg.invalid/main'
        p['business']['megaui'] = ('app', 'main')
        p['urls']['megaui'] = p['urls']['mega2']

        def owner_catalog(**edge):
            c = Catalog()
            c.roles['webowner'] = dict(c.roles['app'], role='webowner', login=False, connlimit=2)
            c.members.append(dict(member='migrate', parent='webowner', **edge))
            c.acls['main'] = [{'schema': 'public', 'nspacl': None, 'relname': 'repo',
                               'relacl': ['app=rw/webowner'], 'owner': 'webowner'}]
            c.default_acls['main'] = [
                {'role': r, 'schema': 'public', 'objtype': objt, 'acl': [f'app={bits}/{r}']}
                for r in ('migrate', 'webowner') for objt, bits in (('r', 'arwd'), ('S', 'rU'))
            ]
            c.dbs['main']['direct'].append('webowner')
            return c

        # Membership without effective INHERIT (including SET-only or bare ADMIN) is unusable in fresh Drizzle session
        for bad_edge in (
            dict(admin=False, inherit=False, set_option=False),
            dict(admin=True, inherit=False, set_option=False),
            dict(admin=False, inherit=False, set_option=True),
            dict(admin=True, inherit=False, set_option=True),
        ):
            with self.subTest(bad_edge=bad_edge):
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_OWNER_UNREACHABLE'):
                    sm.role_precheck(p, owner_catalog(**bad_edge))

        # Effective INHERIT=true (with or without ADMIN / SET) is usable directly without SET ROLE
        for edge in (
            dict(admin=False, inherit=True, set_option=False),
            dict(admin=True, inherit=True, set_option=False),
            dict(admin=False, inherit=True, set_option=True),
        ):
            with self.subTest(edge=edge):
                res = sm.role_precheck(p, owner_catalog(**edge))
                self.assertIn('webowner', res['control_and_migrator_roles'])
                self.assertEqual(res['managed_roles'], ['app'])

    def test_dl85_malformed_nspacl_int_rejected_before_preimage(self):
        c = Catalog()
        c.acls['main'] = [dict(schema='public', nspacl=42,
                                relname=None, relacl=None, owner=None)]
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_UNREADABLE'):
            sm.role_precheck(self.plan, c)
        self.assertTrue(any('pg_namespace' in sql for _, sql in c.calls))

    def test_dl85_b_isolation_role_settings_and_validation(self):
        # Codex P1-1: per-DB role setting on B for app OID (16390) fails in both samples
        c_b = Catalog()
        c_b.dbs['B'].update(owner='control', acl=['control=CTc/control', '=c/control'],
                            direct=['control', 'PUBLIC'], grantees=['control'],
                            active=[], dependencies=[],
                            settings=[{'role': 16390, 'config': ['work_mem=4MB']}])
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_b)

        # App setting on B appearing only on second DB_SQL read must also fail
        c_b_late = Catalog()
        db_reads = [0]
        def on_db_setting(cat, dsn, db, sql):
            db_reads[0] += 1
            if db_reads[0] == 2:
                cat.dbs['B']['settings'] = [{'role': 16390, 'config': ['work_mem=4MB']}]
        c_b_late.hooks['DB'] = on_db_setting
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_b_late)

        # Positive control: DB-wide default (role=0) and unrelated B role OID pass
        c_ok = Catalog()
        c_ok.roles['b_app'] = dict(c_ok.roles['app'], oid=16450, role='b_app')
        c_ok.dbs['B'].update(owner='b_app', acl=['b_app=CTc/b_app'], direct=['b_app'],
                             grantees=['b_app'], active=[], dependencies=[],
                             settings=[{'role': 0, 'config': ['statement_timeout=5s']},
                                       {'role': 16450, 'config': ['work_mem=8MB']}])
        res = sm.role_precheck(self.plan, c_ok)
        self.assertEqual(res['managed_roles'], ['app'])

        # Unknown nonzero role OID in B settings refuses as unreadable
        c_unknown = Catalog()
        c_unknown.dbs['B']['settings'] = [{'role': 999999, 'config': ['work_mem=4MB']}]
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_UNREADABLE'):
            sm.role_precheck(self.plan, c_unknown)

        # Codex P2-1: malformed DB settings & ROLE_SQL oid/create_db fields refuse before copying
        for bad_settings in (
            [None],
            [{'role': 0}],
            [{'role': 0, 'config': [], 'extra': 1}],
            [{'role': True, 'config': None}],
            [{'role': -1, 'config': None}],
            [{'role': 0, 'config': 'work_mem=4MB'}],
            [{'role': 0, 'config': [42]}],
        ):
            with self.subTest(bad_settings=bad_settings):
                c_bad = Catalog()
                c_bad.dbs['main']['settings'] = bad_settings
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_UNREADABLE'):
                    sm.role_precheck(self.plan, c_bad)

        for field, bad_val in (('oid', 0), ('oid', -5), ('oid', True), ('oid', '16390'), ('create_db', 1)):
            with self.subTest(field=field, bad_val=bad_val):
                c_role_bad = Catalog()
                c_role_bad.roles['app'][field] = bad_val
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_UNREADABLE'):
                    sm.role_precheck(self.plan, c_role_bad)

        # Uncast string setrole in DB_SQL settings (e.g. '0' or '16390') must fail closed
        for bad_setrole in ('0', '16390'):
            with self.subTest(bad_setrole=bad_setrole):
                c_str_set = Catalog()
                c_str_set.dbs['main']['settings'][0]['role'] = bad_setrole
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_UNREADABLE'):
                    sm.role_precheck(self.plan, c_str_set)

    def test_dl85_mixed_inherit_then_set_refused_and_valid_chains_accepted(self):
        def _owner_case(chain, use_explicit=False):
            p = plan()
            p['roles']['migrator'] = 'migrate'
            p['urls']['migrator'] = 'postgres://migrate:test@pg.invalid/main'
            p['business']['megaui'] = ('app', 'main')
            p['urls']['megaui'] = p['urls']['mega2']
            if use_explicit:
                p['owner'] = 'webowner'
            c = Catalog()
            c.roles['mig_grp'] = dict(c.roles['app'], role='mig_grp', login=False)
            c.roles['webowner'] = dict(c.roles['app'], role='webowner', login=False, connlimit=2)
            c.dbs['main']['direct'].append('webowner')
            c.members.extend(chain)
            c.acls['main'] = [{'schema': 'public', 'nspacl': None, 'relname': 'repo',
                               'relacl': ['app=rw/webowner'], 'owner': 'webowner'}]
            c.default_acls['main'] = [
                {'role': r, 'schema': 'public', 'objtype': objt, 'acl': [f'app={bits}/{r}']}
                for r in ('migrate', 'webowner') for objt, bits in (('r', 'arwd'), ('S', 'rU'))
            ]
            return p, c

        def _can_alter_repo_without_set_role(cat, migrator_role):
            # PostgreSQL fresh Drizzle session activates only effective INHERIT=true closure, never SET ROLE
            active_roles = sm.usable_inherited({migrator_role}, cat.members)
            repo = next(obj for obj in cat.acls['main'] if obj.get('relname') == 'repo')
            return repo['owner'] in active_roles

        # Codex R14 P1: any chain relying on SET ROLE (inherit->set, all_set, set->inherit) cannot own relations
        # in a fresh Drizzle migration session without SET ROLE and must fail closed BEFORE publication.
        for label, chain in (
            ('mixed_inherit_then_set', [
                dict(member='migrate', parent='mig_grp', admin=False, inherit=True, set_option=False),
                dict(member='mig_grp', parent='webowner', admin=False, inherit=False, set_option=True),
            ]),
            ('all_set', [
                dict(member='migrate', parent='mig_grp', admin=False, inherit=False, set_option=True),
                dict(member='mig_grp', parent='webowner', admin=False, inherit=False, set_option=True),
            ]),
            ('set_then_inherit', [
                dict(member='migrate', parent='mig_grp', admin=False, inherit=False, set_option=True),
                dict(member='mig_grp', parent='webowner', admin=False, inherit=True, set_option=False),
            ]),
        ):
            for use_explicit in (False, True):
                with self.subTest(label=label, use_explicit=use_explicit):
                    p, c = _owner_case(chain, use_explicit=use_explicit)
                    self.assertFalse(_can_alter_repo_without_set_role(c, 'migrate'))
                    with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_OWNER_UNREACHABLE'):
                        sm.role_precheck(p, c)

        # Valid ownership without SET ROLE: multi-hop INHERIT=true and direct migrator-owned relation
        p_inh, c_inh = _owner_case([
            dict(member='migrate', parent='mig_grp', admin=False, inherit=True, set_option=False),
            dict(member='mig_grp', parent='webowner', admin=False, inherit=True, set_option=False),
        ], use_explicit=True)
        self.assertTrue(_can_alter_repo_without_set_role(c_inh, 'migrate'))
        self.assertIn('webowner', sm.role_precheck(p_inh, c_inh)['control_and_migrator_roles'])

        p_dir = plan()
        p_dir['roles']['migrator'] = 'migrate'
        p_dir['urls']['migrator'] = 'postgres://migrate:test@pg.invalid/main'
        p_dir['business']['megaui'] = ('app', 'main')
        p_dir['urls']['megaui'] = p_dir['urls']['mega2']
        c_dir = Catalog()
        c_dir.acls['main'] = [{'schema': 'public', 'nspacl': None, 'relname': 'repo',
                               'relacl': ['app=rw/migrate'], 'owner': 'migrate'}]
        c_dir.default_acls['main'] = [
            {'role': 'migrate', 'schema': 'public', 'objtype': 'r', 'acl': ['app=arwd/migrate']},
            {'role': 'migrate', 'schema': 'public', 'objtype': 'S', 'acl': ['app=rU/migrate']},
        ]
        self.assertTrue(_can_alter_repo_without_set_role(c_dir, 'migrate'))
        self.assertIn('migrate', sm.role_precheck(p_dir, c_dir)['control_and_migrator_roles'])

    def test_dl85_sql_predicates_and_edge_precheck_guards(self):
        # Claude P2-1, R10 P1-1/P2-3, R11 P2-3, R12 P2-2, & R21 P2-1: exact SQL equality + projections + read-only tx wrapper
        self.assertEqual(sm.CREATE_SQL, "SELECT has_schema_privilege(current_user, 'public', 'CREATE') AS allowed")
        self.assertEqual(sm.DB_CREATE_SQL, "SELECT has_database_privilege(current_user, current_database(), 'CREATE') AS allowed")
        self.assertEqual(
            sm.SCHEMA_PRIVS_SQL,
            """SELECT r.rolname AS role,
 has_schema_privilege(r.oid, 'public', 'USAGE') AS has_usage,
 has_schema_privilege(r.oid, 'public', 'CREATE') AS has_create
 FROM pg_catalog.pg_roles r WHERE r.oid IN ({oids}) ORDER BY r.rolname""",
        )
        self.assertEqual(
            sm.ROLE_SQL,
            """SELECT oid::bigint AS oid, rolname AS role, rolsuper AS superuser,
 rolinherit AS inherit, rolcanlogin AS login, rolcreaterole AS create_role,
 rolcreatedb AS create_db, rolbypassrls AS bypass_rls, rolconnlimit AS connlimit,
 CASE WHEN current_setting('server_version_num')::int >= 160000
      THEN pg_has_role(oid, 'pg_signal_backend', 'USAGE')
      ELSE pg_has_role(oid, 'pg_signal_backend', 'MEMBER')
 END AS signal FROM pg_catalog.pg_roles""",
        )
        self.assertEqual(
            sm.MEMBER_SQL,
            """SELECT m.grantor::bigint AS grantor_oid,
 pg_get_userbyid(m.member) AS member, pg_get_userbyid(m.roleid) AS parent,
 m.admin_option AS admin,
 CASE WHEN (row_to_json(m)::jsonb ? 'inherit_option')
      THEN (row_to_json(m)::jsonb ->> 'inherit_option')::boolean
      ELSE (SELECT r.rolinherit FROM pg_catalog.pg_roles r WHERE r.oid = m.member)
 END AS direct_inherit,
 CASE WHEN (row_to_json(m)::jsonb ? 'set_option')
      THEN (row_to_json(m)::jsonb ->> 'set_option')::boolean
      ELSE TRUE
 END AS direct_set,
 pg_has_role(m.member, m.roleid, 'USAGE') AS inherit,
 CASE WHEN current_setting('server_version_num')::int >= 160000
      THEN pg_has_role(m.member, m.roleid, 'SET')
      ELSE TRUE
 END AS set_option
 FROM pg_catalog.pg_auth_members m ORDER BY 1, 2, 3, 4, 5, 6, 7, 8""",
        )
        self.assertEqual(
            sm.DB_SQL,
            """SELECT d.datname AS db, d.oid::bigint AS db_oid, pg_get_userbyid(d.datdba) AS owner, d.datacl AS acl, d.datallowconn AS datallowconn, d.datconnlimit AS datconnlimit,
 ARRAY(SELECT json_build_object('role',setrole::bigint,'config',setconfig) FROM pg_db_role_setting
       WHERE setdatabase = d.oid ORDER BY setrole) AS settings,
 EXISTS(SELECT 1 FROM aclexplode(COALESCE(d.datacl,acldefault('d',d.datdba))) a
        WHERE a.privilege_type='CONNECT' AND a.grantee=0) AS public_connect,
 ARRAY(SELECT DISTINCT a.grantee::bigint
       FROM aclexplode(COALESCE(d.datacl,acldefault('d',d.datdba))) a
       WHERE a.privilege_type='CONNECT' AND a.grantee<>0 ORDER BY 1) AS direct_oids,
 ARRAY(SELECT DISTINCT a.grantee::bigint
       FROM aclexplode(COALESCE(d.datacl,acldefault('d',d.datdba))) a
       WHERE a.grantee<>0 ORDER BY 1) AS grantee_oids,
 ARRAY(SELECT usename FROM pg_stat_activity WHERE datid=d.oid AND usename IS NOT NULL ORDER BY usename) AS active,
 ARRAY(SELECT DISTINCT pg_get_userbyid(refobjid) FROM pg_shdepend
       WHERE dbid=d.oid AND refclassid='pg_authid'::regclass ORDER BY 1) AS dependencies
 FROM pg_catalog.pg_database d""",
        )
        self.assertEqual(
            sm.ACL_SQL,
            """SELECT nspname AS schema, n.nspowner::bigint AS nspowner, nspacl, relname, relacl, pg_get_userbyid(relowner) AS owner,
 c.relkind AS kind, n.oid::bigint AS nspoid, c.oid::bigint AS reloid
 FROM pg_namespace n LEFT JOIN pg_class c ON c.relnamespace=n.oid
 WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
 ORDER BY nspname, relname NULLS FIRST""",
        )
        self.assertEqual(
            sm.DEFAULT_ACL_SQL,
            """SELECT pg_get_userbyid(d.defaclrole) AS role,
 COALESCE(n.nspname, '') AS schema, d.defaclobjtype AS objtype, d.defaclacl AS acl
 FROM pg_catalog.pg_default_acl d
 LEFT JOIN pg_catalog.pg_namespace n ON n.oid = d.defaclnamespace
 ORDER BY 1, 2, 3""",
        )

        # Existing megaui target missing database-level CREATE for migrator refuses EXTERNAL_PG_DB_CREATE_REQUIRED
        p_mig = plan()
        p_mig['roles']['migrator'] = 'migrate'
        p_mig['business']['megaui'] = ('web_app', 'web')
        p_mig['urls']['megaui'] = 'postgres://web_app:test@pg.invalid/web'
        p_mig['urls']['migrator'] = 'postgres://migrate:test@pg.invalid/web'
        p_mig['managed_dbs'] = ['main', 'web']
        c_no_dbcreate = Catalog()
        c_no_dbcreate.roles['web_app'] = dict(c_no_dbcreate.roles['app'], role='web_app')
        c_no_dbcreate.members.append(dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False))
        c_no_dbcreate.dbs['web'] = dict(c_no_dbcreate.dbs['main'], db='web',
                                        direct=['control', 'reader', 'migrate', 'web_app'])
        c_no_dbcreate.acls['web'] = [{'schema': 'public', 'nspacl': ['web_app=UC/control'],
                                      'relname': None, 'relacl': None, 'owner': None}]
        c_no_dbcreate.default_acls['web'] = [
            {'role': 'migrate', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/migrate']},
            {'role': 'migrate', 'schema': 'public', 'objtype': 'S', 'acl': ['web_app=rU/migrate']},
        ]
        c_no_dbcreate.db_create = False
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_DB_CREATE_REQUIRED$'):
            sm.role_precheck(p_mig, c_no_dbcreate)
        c_no_dbcreate.db_create = True
        self.assertEqual(sm.role_precheck(p_mig, c_no_dbcreate)['absent_dbs'], [])

        seen_sql = []
        def fake_quiet(cmd, payload='', env=None):
            seen_sql.append(payload)
            return '[{"ok": true}]'
        with patch.object(sm, 'quiet', side_effect=fake_quiet):
            self.assertEqual(sm.pg_read('postgres://control:pw@pg.invalid/postgres', 'postgres', 'SELECT 1 AS ok'),
                             [{'ok': True}])
        self.assertEqual(len(seen_sql), 1)
        self.assertIn('BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY;', seen_sql[0])
        self.assertIn("SET LOCAL lock_timeout='2s';", seen_sql[0])
        self.assertIn('; ROLLBACK;', seen_sql[0])

        # Claude R10 P2-1: default require() and missing owner role return EXTERNAL_PG_ROLE_PRECHECK_FAILED
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_ROLE_PRECHECK_FAILED$'):
            sm.require(False)
        p_ghost = plan()
        p_ghost['roles']['migrator'] = 'migrate'
        p_ghost['business']['megaui'] = ('app', 'main')
        p_ghost['urls']['megaui'] = p_ghost['urls']['mega2']
        p_ghost['owner'] = 'ghost_owner'
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_ROLE_PRECHECK_FAILED$'):
            sm.role_precheck(p_ghost, Catalog())

        # Claude P2-2: missing ADMIN OPTION specifically raises EXTERNAL_PG_ADMIN_OPTION_REQUIRED
        c_no_adm = Catalog()
        c_no_adm.members = [dict(member='control', parent='app', admin=False, inherit=False, set_option=False)]
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_ADMIN_OPTION_REQUIRED'):
            sm.role_precheck(self.plan, c_no_adm)

        # Claude P2-2: 2nd business DSN lacking CREATE refuses
        p_two = plan()
        p_two['managed_dbs'] = ['main', 'views']
        p_two['business']['views'] = ('viewer', 'views')
        p_two['roles']['views'] = 'viewer'
        p_two['urls']['views'] = 'postgres://viewer:test@pg.invalid/views'
        c_two = Catalog()
        c_two.roles['viewer'] = dict(c_two.roles['app'], role='viewer')
        c_two.members.append(dict(member='control', parent='viewer', admin=True, inherit=False, set_option=False))
        c_two.dbs['views'] = dict(c_two.dbs['main'], db='views',
                                  direct=['control', 'reader', 'migrate', 'viewer'])
        def second_dsn_no_create(dsn, db, sql, params=()):
            if 'has_schema_privilege' in sql:
                return [{'allowed': db == 'main'}]
            return c_two(dsn, db, sql, params)
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SCHEMA_CREATE_REQUIRED'):
            sm.role_precheck(p_two, second_dsn_no_create)

        # Claude P2-2: unlimited (-1) mega2_migrator connlimit passes
        c_unlim = Catalog()
        c_unlim.roles['migrate']['connlimit'] = -1
        self.assertEqual(sm.role_precheck(self.plan, c_unlim)['external_pg_lock_state']['orig_role_connlimits']['migrate'], -1)

        # Claude P2-2: late-appearing absent website DB during sampling raises EXTERNAL_PG_CATALOG_CHANGED
        p_abs = sm.external_plan(dict(external_values(), **{
            'deployment.mode': 'megaui',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        }), 'megaui')
        c_abs = Catalog()
        c_abs.roles['web_app'] = dict(c_abs.roles['app'], role='web_app')
        c_abs.roles['web_mig'] = dict(c_abs.roles['migrate'], role='web_mig')
        c_abs.roles['init'] = dict(c_abs.roles['reader'], role='init', create_db=True)
        c_abs.members.append(dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False))
        c_abs.members.append(dict(member='init', parent='control', admin=False, inherit=False, set_option=True))
        c_abs.dbs['main']['direct'] = ['control', 'reader', 'migrate', 'init', 'web_mig', 'app']

        db_reads = [0]
        def late_web(cat, dsn, db, sql):
            db_reads[0] += 1
            if db_reads[0] == 2:
                cat.dbs['web'] = dict(cat.dbs['main'], db='web')
        c_abs.hooks['DB'] = late_web
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_CHANGED'):
            sm.role_precheck(p_abs, c_abs, absent_dbs=['web'])

        # Absent web DB requires CREATEDB and SET ROLE transfer to admin (when init != admin)
        c_no_cdb = copy.deepcopy(c_abs)
        c_no_cdb.hooks.clear()
        c_no_cdb.dbs.pop('web', None)
        c_no_cdb.roles['init']['create_db'] = False
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CREATEDB_REQUIRED'):
            sm.role_precheck(p_abs, c_no_cdb, absent_dbs=['web'])

        c_no_xfer = copy.deepcopy(c_abs)
        c_no_xfer.hooks.clear()
        c_no_xfer.dbs.pop('web', None)
        c_no_xfer.members = [m for m in c_no_xfer.members if m['member'] != 'init']
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_OWNER_TRANSFER_REQUIRED'):
            sm.role_precheck(p_abs, c_no_xfer, absent_dbs=['web'])

    def _setup_real_node_bootstrap_env(self, td, initial_state):
        node_bin = shutil.which('node')
        self.assertIsNotNone(node_bin, 'real node binary is required (no skip allowed)')
        base = Path(td)
        app_db = base / 'app' / 'packages' / 'database'
        pg_dir = app_db / 'node_modules' / 'pg'
        pg_dir.mkdir(parents=True)
        (app_db / 'package.json').write_text('{"name":"db","version":"1.0.0"}\n', encoding='utf-8')
        bindir = base / 'bin'
        bindir.mkdir()
        state_file = base / 'pg_state.json'
        sql_log = base / 'sql.log'
        pnpm_log = base / 'pnpm.log'
        state_file.write_text(json.dumps(initial_state), encoding='utf-8')

        fake_pg_js = r"""
const fs = require('fs');
const stateFile = process.env.PG_STATE_FILE;
const sqlLog = process.env.PG_SQL_LOG;

function readState() {
  return JSON.parse(fs.readFileSync(stateFile, 'utf8'));
}
function writeState(st) {
  fs.writeFileSync(stateFile, JSON.stringify(st), 'utf8');
}
function aclNewOwner(aclVal, oldOwner, newOwner) {
  if (aclVal === null) return null;
  const merged = new Map();
  for (const item of aclVal) {
    const eq = item.indexOf('=');
    const slash = item.indexOf('/', eq);
    let g = item.slice(0, eq);
    const privs = item.slice(eq + 1, slash);
    let r = item.slice(slash + 1);
    if (g === oldOwner) g = newOwner;
    if (r === oldOwner) r = newOwner;
    const k = g + '\0' + r;
    merged.set(k, (merged.get(k) || '') + privs);
  }
  const out = [];
  for (const [k, p] of merged.entries()) {
    const [g, r] = k.split('\0');
    out.push(g + '=' + Array.from(new Set(p.split(''))).sort().join('') + '/' + r);
  }
  return out;
}
function parseAclGrantees(aclVal, owner) {
  if (aclVal === null) return { hasPublic: true, named: [owner] };
  let hasPublic = false;
  const s = new Set();
  for (const item of aclVal) {
    const eq = item.indexOf('=');
    const slash = item.indexOf('/', eq);
    const privs = item.slice(eq + 1, slash);
    if (!privs.includes('c')) continue;
    const rawName = item.slice(0, eq);
    if (!rawName) {
      hasPublic = true;
    } else {
      const name = rawName.startsWith('"') && rawName.endsWith('"')
        ? rawName.slice(1, -1).replace(/""/g, '"')
        : rawName;
      s.add(name);
    }
  }
  return { hasPublic, named: Array.from(s).sort() };
}
function unquoteIdent(q) {
  const s = q.trim();
  if (s.startsWith('"') && s.endsWith('"')) return s.slice(1, -1).replace(/""/g, '"');
  return s;
}
function splitIdentList(s) {
  const out = [];
  let cur = '';
  let inQ = false;
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (ch === '"') { inQ = !inQ; cur += ch; }
    else if (ch === ',' && !inQ) { out.push(unquoteIdent(cur)); cur = ''; }
    else { cur += ch; }
  }
  if (cur.trim()) out.push(unquoteIdent(cur));
  return out;
}

class Client {
  constructor(opts) {
    const u = new URL(opts.connectionString);
    this.login = decodeURIComponent(u.username);
    this.db = decodeURIComponent(u.pathname.slice(1));
    this.sessionRole = null;
    this.connected = false;
  }
  effRole() { return this.sessionRole || this.login; }
  async connect() {
    const st = readState();
    st.activeByUser = st.activeByUser || {};
    st.peakByUser = st.peakByUser || {};
    const cur = st.activeByUser[this.login] || 0;
    const lim = (st.connLimits && Object.prototype.hasOwnProperty.call(st.connLimits, this.login))
      ? st.connLimits[this.login] : -1;
    if (lim !== -1 && cur >= lim) {
      throw new Error('TOO_MANY_CONNECTIONS_FOR_ROLE:' + this.login);
    }
    const rec = st.dbs[this.db];
    if (!rec) throw new Error('DB_MISSING:' + this.db);
    if (rec.allowConnections === false) throw new Error('ALLOW_CONNECTIONS_FALSE:' + this.db);
    const info = parseAclGrantees(rec.acl, rec.owner);
    if (!info.hasPublic && !info.named.includes(this.login)) {
      throw new Error('CONNECT_DENIED:' + this.login + '@' + this.db);
    }
    const nextCount = cur + 1;
    st.activeByUser[this.login] = nextCount;
    st.peakByUser[this.login] = Math.max(st.peakByUser[this.login] || 0, nextCount);
    writeState(st);
    this.connected = true;
  }
  async end() {
    if (!this.connected) return;
    this.connected = false;
    const st = readState();
    st.activeByUser = st.activeByUser || {};
    const cur = st.activeByUser[this.login] || 0;
    if (cur > 0) st.activeByUser[this.login] = cur - 1;
    writeState(st);
  }
  async query(sql, params) {
    const clean = sql.trim();
    fs.appendFileSync(sqlLog, JSON.stringify([this.db, this.effRole(), clean, params || []]) + '\n');
    const failPrefix = process.env.PG_FAIL_SQL_PREFIX || '';
    if (failPrefix && clean.startsWith(failPrefix)) {
      throw new Error('INJECTED_PG_FAILURE:' + clean);
    }
    const st = readState();
    let m;
    if ((m = /^SELECT 1 FROM pg_database WHERE datname = '([^']+)'$/.exec(clean))) {
      return { rowCount: st.dbs[m[1]] ? 1 : 0, rows: st.dbs[m[1]] ? [{ '?column?': 1 }] : [] };
    }
    if ((m = /^CREATE DATABASE ("(?:[^"]|"")+")(?:\s+WITH\s+ALLOW_CONNECTIONS\s+(true|false))?$/.exec(clean))) {
      const dbName = unquoteIdent(m[1]);
      if (st.dbs[dbName]) throw new Error('DB_EXISTS:' + dbName);
      st.nextDbOid = (st.nextDbOid || 16400) + 1;
      st.dbs[dbName] = {
        oid: st.nextDbOid,
        comment: null,
        owner: this.effRole(),
        acl: null,
        dbCreate: [],
        schemaPrivs: {},
        defaultAcl: [],
        relations: [],
        allowConnections: m[2] ? m[2] === 'true' : true,
      };
      writeState(st);
      return { rowCount: 0, rows: [] };
    }
    if ((m = /^ALTER DATABASE ("(?:[^"]|"")+") WITH ALLOW_CONNECTIONS (true|false)$/.exec(clean))) {
      const dbName = unquoteIdent(m[1]);
      const rec = st.dbs[dbName];
      if (!rec) throw new Error('DB_MISSING');
      if (rec.owner !== this.effRole()) throw new Error('NOT_OWNER:' + this.effRole());
      rec.allowConnections = m[2] === 'true';
      writeState(st);
      return { rowCount: 0, rows: [] };
    }
    if ((m = /^ALTER DATABASE ("(?:[^"]|"")+") OWNER TO ("(?:[^"]|"")+")$/.exec(clean))) {
      const dbName = unquoteIdent(m[1]);
      const newOwner = unquoteIdent(m[2]);
      const rec = st.dbs[dbName];
      if (!rec) throw new Error('DB_MISSING');
      if (rec.owner !== this.effRole()) throw new Error('NOT_OWNER:' + this.effRole());
      rec.acl = aclNewOwner(rec.acl, rec.owner, newOwner);
      rec.owner = newOwner;
      writeState(st);
      return { rowCount: 0, rows: [] };
    }
    if ((m = /^SET ROLE ("(?:[^"]|"")+")$/.exec(clean))) {
      this.sessionRole = unquoteIdent(m[1]);
      return { rowCount: 0, rows: [] };
    }
    if (clean === 'RESET ROLE') {
      this.sessionRole = null;
      return { rowCount: 0, rows: [] };
    }
    if ((m = /^REVOKE CONNECT ON DATABASE ("(?:[^"]|"")+") FROM PUBLIC$/.exec(clean))) {
      const rec = st.dbs[unquoteIdent(m[1])];
      if (rec.owner !== this.effRole()) throw new Error('NOT_OWNER:' + this.effRole());
      if (rec.acl === null) rec.acl = ['=c/' + rec.owner, rec.owner + '=CTc/' + rec.owner];
      rec.acl = rec.acl.filter((e) => !e.startsWith('='));
      writeState(st);
      return { rowCount: 0, rows: [] };
    }
    if ((m = /^GRANT CONNECT ON DATABASE ("(?:[^"]|"")+") TO (.+)$/.exec(clean))) {
      const rec = st.dbs[unquoteIdent(m[1])];
      if (rec.owner !== this.effRole()) throw new Error('NOT_OWNER:' + this.effRole());
      if (rec.acl === null) rec.acl = ['=c/' + rec.owner, rec.owner + '=CTc/' + rec.owner];
      const existing = new Set(rec.acl.map((e) => e.slice(0, e.indexOf('='))));
      for (const role of splitIdentList(m[2])) {
        if (!existing.has(role)) rec.acl.push(role + '=c/' + rec.owner);
      }
      writeState(st);
      return { rowCount: 0, rows: [] };
    }
    if ((m = /^GRANT CREATE ON DATABASE ("(?:[^"]|"")+") TO (.+)$/.exec(clean))) {
      const rec = st.dbs[unquoteIdent(m[1])];
      if (rec.owner !== this.effRole()) throw new Error('NOT_OWNER:' + this.effRole());
      for (const role of splitIdentList(m[2])) {
        if (!rec.dbCreate.includes(role)) rec.dbCreate.push(role);
      }
      writeState(st);
      return { rowCount: 0, rows: [] };
    }
    if ((m = /^COMMENT ON DATABASE ("(?:[^"]|"")+") IS '((?:[^']|'')*)'$/.exec(clean))) {
      const rec = st.dbs[unquoteIdent(m[1])];
      if (!rec) throw new Error('DB_MISSING');
      if (rec.owner !== this.effRole()) throw new Error('NOT_OWNER:' + this.effRole());
      rec.comment = m[2].replace(/''/g, "'");
      writeState(st);
      return { rowCount: 0, rows: [] };
    }
    if ((m = /^GRANT USAGE, CREATE ON SCHEMA public TO (.+)$/.exec(clean))) {
      const rec = st.dbs[this.db];
      if (rec.owner !== this.effRole()) throw new Error('NOT_SCHEMA_OWNER:' + this.effRole() + '!=' + rec.owner);
      for (const role of splitIdentList(m[1])) {
        rec.schemaPrivs[role] = { usage: true, create: true };
      }
      writeState(st);
      return { rowCount: 0, rows: [] };
    }
    if ((m = /^ALTER DEFAULT PRIVILEGES FOR ROLE ("(?:[^"]|"")+") IN SCHEMA public GRANT (.+) ON (TABLES|SEQUENCES) TO ("(?:[^"]|"")+")$/.exec(clean))) {
      const rec = st.dbs[this.db];
      if (!rec.defaultAcl) rec.defaultAcl = [];
      rec.defaultAcl.push({
        by: this.effRole(),
        forRole: unquoteIdent(m[1]),
        privs: m[2].trim(),
        kind: m[3],
        to: unquoteIdent(m[4]),
      });
      writeState(st);
      return { rowCount: 0, rows: [] };
    }
    if (clean.includes('FROM pg_catalog.pg_database d WHERE d.datname = $2')) {
      const [mig, dbName, appUser] = params;
      const rec = st.dbs[dbName];
      if (!rec) return { rowCount: 0, rows: [] };
      const migOk = rec.owner === mig || rec.dbCreate.includes(mig);
      const info = parseAclGrantees(rec.acl, rec.owner);
      const appOk = Boolean(appUser && (rec.owner === appUser || info.hasPublic || info.named.includes(appUser)));
      const directVal = (clean.includes('pg_get_userbyid(a.grantee)::text') && clean.includes('::text[]'))
        ? info.named
        : '{' + info.named.join(',') + '}';
      return {
        rowCount: 1,
        rows: [{
          db_oid: String(rec.oid || 16400),
          db_name: dbName,
          db_comment: rec.comment === undefined ? null : rec.comment,
          owner: rec.owner,
          datallowconn: rec.allowConnections !== false,
          public_connect: info.hasPublic,
          direct_connect: directVal,
          mig_db_create: migOk,
          app_db_connect: appOk,
        }],
      };
    }
    if (clean.includes('FROM unnest($1::text[]) AS r')) {
      const rec = st.dbs[this.db];
      const rows = (params[0] || []).map((r) => {
        const sp = rec.schemaPrivs[r] || {};
        const isOwn = rec.owner === r;
        return { role: r, has_usage: Boolean(isOwn || sp.usage), has_create: Boolean(isOwn || sp.create) };
      });
      return { rowCount: rows.length, rows };
    }
    if (clean.includes('FROM pg_catalog.pg_default_acl d')) {
      const rec = st.dbs[this.db];
      const [appUser, reqRoles] = params;
      const usageRoles = new Set([appUser]);
      let added = true;
      while (added) {
        added = false;
        for (const [mem, par] of (st.usageMemberships || [])) {
          if (usageRoles.has(mem) && !usageRoles.has(par)) {
            usageRoles.add(par);
            added = true;
          }
        }
      }
      const out = [];
      for (const d of (rec.defaultAcl || [])) {
        const schema = d.schema === undefined ? 'public' : d.schema;
        if (schema !== 'public' || !reqRoles.includes(d.forRole) || !usageRoles.has(d.to)) continue;
        const objtype = d.kind === 'TABLES' ? 'r' : 'S';
        const privs = d.privs.split(',').map((s) => s.trim()).filter(Boolean).sort();
        out.push({ for_role: d.forRole, objtype, privs });
      }
      return { rowCount: out.length, rows: out };
    }
    if (clean.includes('FROM pg_catalog.pg_roles') && clean.includes('ANY($1::text[])')) {
      const superSet = new Set(st.superRoles || ['postgres']);
      const missingSet = new Set(st.missingRoles || []);
      const nologinSet = new Set(st.nologinRoles || []);
      const rows = (params[0] || [])
        .filter((r) => typeof r === 'string' && !missingSet.has(r))
        .map((r) => ({ role: r, is_super: superSet.has(r), can_login: !nologinSet.has(r) }));
      return { rowCount: rows.length, rows };
    }
    if (clean.includes('FROM pg_catalog.pg_class c')) {
      const rec = st.dbs[this.db];
      const filterPg = clean.includes("!~ '^pg_'");
      const filterInfo = clean.includes('information_schema');
      const allRels = (rec.relations || []).concat([{ schema: 'pg_catalog', name: 'pg_class', owner: 'postgres' }]);
      const superSet = new Set(st.superRoles || ['postgres']);
      const migRole = (params && params[0]) || '';
      const migUsage = new Set(migRole ? [migRole] : []);
      let added = true;
      while (added) {
        added = false;
        for (const [mem, par] of (st.usageMemberships || [])) {
          if (migUsage.has(mem) && !migUsage.has(par)) {
            migUsage.add(par);
            added = true;
          }
        }
      }
      const seen = new Set();
      const rows = [];
      for (const rel of allRels) {
        const sch = rel.schema || 'public';
        if (filterPg && sch.startsWith('pg_')) continue;
        if (filterInfo && sch === 'information_schema') continue;
        const isSup = superSet.has(rel.owner);
        const hasUsage = migUsage.has(rel.owner);
        const key = rel.owner + ':' + isSup + ':' + hasUsage;
        if (!seen.has(key)) {
          seen.add(key);
          rows.push({ owner: rel.owner, is_super: isSup, has_usage: hasUsage });
        }
      }
      return { rowCount: rows.length, rows };
    }
    throw new Error('UNHANDLED_SQL:' + clean);
  }
}
module.exports = { Client };
"""
        (pg_dir / 'index.js').write_text(fake_pg_js, encoding='utf-8')
        pnpm_stub = bindir / 'pnpm'
        pnpm_stub.write_text(f'#!/bin/sh\necho "$*" >> "{pnpm_log}"\n', encoding='utf-8')
        pnpm_stub.chmod(0o755)
        node_dir = str(Path(node_bin).parent)
        run_env = {
            'PATH': f'{bindir}:{node_dir}:/bin:/usr/bin',
            'DATABASE_ADMIN_URL': 'postgresql://init:pw@pg.invalid/postgres',
            'DATABASE_URL': 'postgresql://web_mig:pw@pg.invalid/web',
            'PG_STATE_FILE': str(state_file),
            'PG_SQL_LOG': str(sql_log),
        }
        return app_db, state_file, sql_log, pnpm_log, run_env

    def test_dl85_non_prebuilt_bootstrap_rerun_contract(self):
        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        cat = Catalog()
        cat.roles['web_app'] = dict(cat.roles['app'], role='web_app')
        cat.roles['web_mig'] = dict(cat.roles['migrate'], role='web_mig')
        cat.roles['init'] = dict(cat.roles['reader'], role='init', create_db=True)
        cat.members.append(dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False))
        cat.members.append(dict(member='init', parent='control', admin=False, inherit=False, set_option=True))
        cat.dbs['main']['direct'] = ['control', 'reader', 'migrate', 'init', 'web_mig', 'app']

        def run1_read(dsn, db, sql, params=()):
            if sql == 'SELECT current_database()':
                if db == 'web':
                    raise sm.Refusal('PROBE_FAILED')
                return [{'current_database': db}]
            if 'pg_database WHERE datname = ANY' in sql:
                return []
            return cat(dsn, db, sql, params)

        with patch.object(sm, 'pg_read', side_effect=run1_read):
            plan_run1 = sm.verify_external(vals)
        self.assertEqual(plan_run1['role_precheck']['absent_dbs'], ['web'])
        self.assertEqual(plan_run1['absent_dbs'], ['web'])

        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        # Slice full website-db-init command[-1] including `cd /app/packages/database && pnpm exec drizzle-kit migrate`
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        self.assertIn('/app/packages/database/package.json', full_wrapper)
        self.assertIn('cd /app/packages/database && pnpm exec drizzle-kit migrate', full_wrapper)

        model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}
        rendered = compose_gen.external_compose(model, Path('/nonexistent'), plan_run1, sm.external_env(plan_run1, {}))
        persisted_cmd = rendered['services']['website-db-init']['command']

        # Execute the REAL node binary + fake pg + full /bin/sh -ec wrapper (including pnpm exec drizzle-kit migrate)
        with TemporaryDirectory() as td:
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(
                td, {
                    'connLimits': {'init': 1, 'web_mig': 1, 'web_app': 1},
                    'dbs': {'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}}},
                }
            )
            run_cmd = list(persisted_cmd[:-1]) + [persisted_cmd[-1].replace('/app/packages/database', str(app_db))]

            # 1st run (absent -> creates DB, transfers owner FIRST, sets role, revokes PUBLIC, grants CONNECT + DB CREATE + schema)
            proc1 = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(proc1.returncode, 0, proc1.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

            executed = [json.loads(ln) for ln in sql_log.read_text(encoding='utf-8').splitlines()]
            admin_sqls = [row[2] for row in executed]
            idx_create = next(i for i, s in enumerate(admin_sqls) if s == 'CREATE DATABASE "web" WITH ALLOW_CONNECTIONS false')
            idx_alter = next(i for i, s in enumerate(admin_sqls) if s == 'ALTER DATABASE "web" OWNER TO "control"')
            idx_set = next(i for i, s in enumerate(admin_sqls) if s == 'SET ROLE "control"')
            idx_rev = next(i for i, s in enumerate(admin_sqls) if s == 'REVOKE CONNECT ON DATABASE "web" FROM PUBLIC')
            idx_gc = next(i for i, s in enumerate(admin_sqls) if s.startswith('GRANT CONNECT ON DATABASE "web" TO '))
            idx_gdbc = next(i for i, s in enumerate(admin_sqls) if s == 'GRANT CREATE ON DATABASE "web" TO "web_mig"')
            idx_allow = next(i for i, s in enumerate(admin_sqls) if s == 'ALTER DATABASE "web" WITH ALLOW_CONNECTIONS true')
            self.assertLess(idx_create, idx_alter)
            self.assertLess(idx_alter, idx_set)
            self.assertLess(idx_set, idx_rev)
            self.assertLess(idx_rev, idx_gc)
            self.assertLess(idx_rev, idx_gdbc)
            self.assertLess(idx_gc, idx_allow)
            self.assertLess(idx_gdbc, idx_allow)
            self.assertIn('RESET ROLE', admin_sqls)
            self.assertTrue(any(row[0] == 'web' and row[1] == 'control'
                                and row[2] == 'GRANT USAGE, CREATE ON SCHEMA public TO "web_app", "web_mig"'
                                for row in executed))
            self.assertTrue(any(
                row[0] == 'web' and row[1] == 'web_mig'
                and row[2] == 'ALTER DEFAULT PRIVILEGES FOR ROLE "web_mig" IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "web_app"'
                for row in executed
            ))
            self.assertTrue(any(
                row[0] == 'web' and row[1] == 'web_mig'
                and row[2] == 'ALTER DEFAULT PRIVILEGES FOR ROLE "web_mig" IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "web_app"'
                for row in executed
            ))
            self.assertTrue(any(
                row[0] == 'web' and row[1] == 'control'
                and row[2] == 'ALTER DEFAULT PRIVILEGES FOR ROLE "control" IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "web_app"'
                for row in executed
            ))
            self.assertTrue(any(
                row[0] == 'web' and row[1] == 'control'
                and row[2] == 'ALTER DEFAULT PRIVILEGES FOR ROLE "control" IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "web_app"'
                for row in executed
            ))

            # Inspect persisted fake PG state after aclnewowner + grants -> feed into Run 2 verify_external
            st_after = json.loads(state_file.read_text(encoding='utf-8'))['dbs']['web']
            self.assertEqual(st_after['owner'], 'control')
            self.assertTrue(st_after['allowConnections'])
            self.assertIn('init=c/control', st_after['acl'])
            self.assertIn('web_mig', st_after['dbCreate'])

            # 2nd run of the EXACT SAME persisted command must pass idempotently via post-bootstrap verification!
            proc2 = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(),
                             ['exec drizzle-kit migrate', 'exec drizzle-kit migrate'])

            cat_post = copy.deepcopy(cat)
            direct_after = sorted({e.split('=', 1)[0] or 'PUBLIC' for e in st_after['acl']})
            cat_post.dbs['web'] = dict(db='web', owner=st_after['owner'], acl=st_after['acl'], settings=[],
                                       direct=direct_after, active=[], dependencies=[])
            cat_post.acls['web'] = [{'schema': 'public', 'nspacl': ['web_app=UC/control', 'web_mig=UC/control'],
                                     'relname': None, 'relacl': None, 'owner': None}]
            cat_post.default_acls['web'] = [
                {'role': d['forRole'], 'schema': 'public',
                 'objtype': 'r' if d['kind'] == 'TABLES' else 'S',
                 'acl': [f"{d['to']}={'arwd' if d['kind'] == 'TABLES' else 'rU'}/{d['forRole']}"]}
                for d in st_after['defaultAcl']
            ]
            def run2_ok_read(dsn, db, sql, params=()):
                if sql == 'SELECT current_database()':
                    return [{'current_database': db}]
                return cat_post(dsn, db, sql, params)
            with patch.object(sm, 'pg_read', side_effect=run2_ok_read):
                plan_run2 = sm.verify_external(vals)
            self.assertEqual(plan_run2['role_precheck']['absent_dbs'], [])

        # Same-creator (db_init_admin == admin) completes bootstrap + pnpm cleanly without ALTER DATABASE
        vals_same = dict(vals, **{'database.external_db_init_admin_url': vals['database.external_admin_url']})
        plan_same = sm.external_plan(vals_same, 'megaui')
        plan_same['absent_dbs'] = ['web']
        with TemporaryDirectory() as td_same:
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(
                td_same, {
                    'connLimits': {'control': 1, 'web_mig': 1, 'web_app': 1},
                    'dbs': {'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}}},
                }
            )
            run_env['DATABASE_ADMIN_URL'] = 'postgresql://control:pw@pg.invalid/postgres'
            rend_same = compose_gen.external_compose(model, Path('/nonexistent'), plan_same, sm.external_env(plan_same, {}))
            cmd_same = rend_same['services']['website-db-init']['command']
            proc_same = subprocess.run(
                list(cmd_same[:-1]) + [cmd_same[-1].replace('/app/packages/database', str(app_db))],
                env=run_env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(proc_same.returncode, 0, proc_same.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])
            same_sqls = [json.loads(ln)[2] for ln in sql_log.read_text(encoding='utf-8').splitlines()]
            self.assertFalse(any(' OWNER TO ' in s for s in same_sqls))
            self.assertIn('ALTER DATABASE "web" WITH ALLOW_CONNECTIONS true', same_sqls)

        # Bare CREATE DATABASE (owner=init != admin, acl=None, direct=['PUBLIC','init']) refuses on Run 2 verify_external
        cat_bare = copy.deepcopy(cat)
        cat_bare.dbs['web'] = dict(db='web', owner='init', acl=None, settings=[],
                                   direct=['PUBLIC', 'init'], active=[], dependencies=[])
        with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                [{'current_database': db}] if sql == 'SELECT current_database()' else cat_bare(dsn, db, sql, params))):
            with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_REVOKE_AUTHORITY_REQUIRED'):
                sm.verify_external(vals)

    def test_dl85_expect_absent_container_preflight_blocks_drizzle_migrate(self):
        # Codex R10 P1-3 & R11 P1-1/P2: real node + fake pg + full wrapper verifies negative & positive cases
        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo',
            'database.mode': 'external',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {
            'services': {
                'postgres': {'image': 'postgres:18'},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'mega2:1'},
                'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]},
                'megaui-collab': {'image': 'collab:1'},
                'megaui-next': {'image': 'megaui:1'},
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
        }
        plan_obj = sm.external_plan(vals, 'megaui')
        env_map = sm.external_env(plan_obj, {})

        std_default_acl = [
            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
        ]
        boot_default_acl = std_default_acl + [
            {'by': 'control', 'forRole': 'control', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
            {'by': 'control', 'forRole': 'control', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
        ]
        bad_states = (
            # Unauthorized pre-existing DB (wrong owner + PUBLIC CONNECT) under expectAbsent=True -> WEBSITE_DB_UNEXPECTED_STATE / 0 pnpm calls
            ('absent_wrong_owner', ['web'], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'stranger', 'acl': None, 'dbCreate': [], 'schemaPrivs': {},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            # Pre-existing DB missing migrator CREATE ON DATABASE -> WEBSITE_DB_UNEXPECTED_STATE / 0 pnpm calls
            ('absent_no_db_create', ['web'], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': [],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            # Claude R12 P2-1: expectAbsent=True with ownerOk=True, connectOk=False (PUBLIC CONNECT)
            ('absent_public_connect', ['web'], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['=c/control', 'control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            # Claude R12 P2-1: expectAbsent=True with ownerOk=True, connectOk=False (extra third-party grantee)
            ('absent_extra_connect', ['web'], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control', 'stranger=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            # Claude R12 P2-1: expectAbsent=True with ownerOk=True, connectOk=False (missing required control role)
            ('absent_missing_control_connect', ['web'], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            # Claude R12 P2-1: expectAbsent=True with ownerOk && connectOk=True, schemaOk=False (missing USAGE / CREATE)
            ('absent_missing_schema_usage', ['web'], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': False, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            ('absent_missing_schema_create', ['web'], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': False}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            ('absent_closed_db', ['web'], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'allowConnections': False,
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            ('absent_app_owned_relation', ['web'], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl),
                        'relations': [{'schema': 'public', 'name': 'dl85_marker', 'owner': 'web_app'}]},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            ('absent_engine_managed_role_owned_relation', ['web'], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl),
                        'relations': [{'schema': 'public', 'name': 'dl85_other_biz', 'owner': 'app'}]},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            # Codex R12 P1-1: expectAbsent=False drift cases before drizzle-kit migrate
            ('existing_missing_exporter', [], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            ('existing_public_connect', [], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['=c/control', 'control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            ('existing_wrong_owner', [], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'stranger',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            ('existing_missing_db_create', [], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': [],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            ('existing_missing_schema_create', [], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': False},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            ('existing_missing_schema_usage', [], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': False, 'create': True}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            # Codex R13 P1: existing website target loses web_app CONNECT (other grants + schemaPrivs intact)
            ('existing_missing_web_app_connect', [], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            ('existing_closed_db', [], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'allowConnections': False,
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(boot_default_acl)},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            ('existing_new_unverified_owner', [], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(std_default_acl),
                        'relations': [{'schema': 'public', 'name': 'rogue_tbl', 'owner': 'stranger'}]},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            ('existing_postgres_superuser_owner', [], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(std_default_acl),
                        'relations': [{'schema': 'public', 'name': 'sup_tbl', 'owner': 'postgres'}]},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            ('existing_promoted_migrator_superuser', [], {'superRoles': ['postgres', 'web_mig'], 'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(std_default_acl),
                        'relations': [{'schema': 'public', 'name': 'drizzle_migrations', 'owner': 'web_mig'}]},
            }}, 'WEBSITE_DB_UNEXPECTED_STATE'),
            # Missing DB when expectAbsent=False -> WEBSITE_DB_MISSING_AFTER_PRECHECK / 0 pnpm calls
            ('existing_missing_db', [], {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
            }}, 'WEBSITE_DB_MISSING_AFTER_PRECHECK'),
        )
        for label, absent_list, pg_state, expected_err in bad_states:
            with self.subTest(case=label, expected_err=expected_err), TemporaryDirectory() as td:
                root = Path(td) / 'root'
                root.mkdir()
                app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td, pg_state)
                rendered = sm.render(
                    root, model, env_map, vals,
                    verified={'absent_dbs': absent_list, **({'website_db_oid': 16400} if not absent_list else {})},
                )
                cmd = rendered['services']['website-db-init']['command']
                run_cmd = list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))]
                proc = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(expected_err, proc.stderr)
                self.assertFalse(pnpm_log.exists(), 'drizzle-kit migrate must NOT run on state mismatch')

        # Positive matching existing-DB control (expectAbsent=False, web exists) runs pnpm once
        with TemporaryDirectory() as td_ok:
            root = Path(td_ok) / 'root'
            root.mkdir()
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(
                td_ok, {'dbs': {
                    'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                    'web': {'comment': 'mega2:website-db-init:demo:web',
                            'owner': 'control',
                            'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                    'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                            'dbCreate': ['web_mig'],
                            'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                            'web_mig': {'usage': True, 'create': True}},
                            'defaultAcl': list(std_default_acl)},
                }}
            )
            rendered = sm.render(root, model, env_map, vals, verified={'absent_dbs': [], 'website_db_oid': 16400})
            cmd = rendered['services']['website-db-init']['command']
            js = cmd[-1]
            b64 = js.split("Buffer.from('", 1)[1].split("', 'base64')", 1)[0]
            cfg = json.loads(base64.b64decode(b64).decode('utf-8'))
            self.assertIn('d.oid::bigint::text AS db_oid,', cfg['checkDbSql'])
            self.assertIn('d.datname::text AS db_name,', cfg['checkDbSql'])
            self.assertIn("pg_catalog.shobj_description(d.oid, 'pg_database')::text AS db_comment,", cfg['checkDbSql'])
            self.assertEqual(cfg['targetDbOid'], '16400')
            self.assertEqual(cfg['bootstrapTag'], 'mega2:website-db-init:demo:web')
            self.assertIn('pg_get_userbyid(a.grantee)::text', cfg['checkDbSql'])
            self.assertIn('::text[] AS direct_connect', cfg['checkDbSql'])
            self.assertIn("WHERE a.privilege_type='CONNECT' AND a.grantee=0) AS public_connect,", cfg['checkDbSql'])
            self.assertIn("d.datallowconn AS datallowconn,", cfg['checkDbSql'])
            self.assertIn("COALESCE((SELECT has_database_privilege(r.oid, d.oid, 'CREATE') FROM pg_catalog.pg_roles r WHERE r.rolname = $1), false) AS mig_db_create,", cfg['checkDbSql'])
            self.assertIn("COALESCE((SELECT has_database_privilege(r.oid, d.oid, 'CONNECT') FROM pg_catalog.pg_roles r WHERE r.rolname = $3), false) AS app_db_connect", cfg['checkDbSql'])
            self.assertIn("COALESCE(has_schema_privilege(pr.oid, 'public', 'USAGE'), false) AS has_usage,", cfg['checkSchemaSql'])
            self.assertIn("COALESCE(has_schema_privilege(pr.oid, 'public', 'CREATE'), false) AS has_create", cfg['checkSchemaSql'])
            self.assertIn("WHERE n.nspname = 'public'", cfg['checkDefaultPrivsSql'])
            self.assertIn("AND (a.grantee = ar.oid OR pg_has_role(ar.oid, a.grantee, 'USAGE'))", cfg['checkDefaultPrivsSql'])
            self.assertIn("AND d.defaclobjtype IN ('r', 'S')", cfg['checkDefaultPrivsSql'])
            self.assertEqual(
                cfg['checkManagedRolesSql'],
                "SELECT rolname::text AS role, rolsuper AS is_super, rolcanlogin AS can_login "
                "FROM pg_catalog.pg_roles WHERE rolname = ANY($1::text[])",
            )
            self.assertEqual(
                cfg['checkRelOwnersSql'],
                "SELECT DISTINCT pg_get_userbyid(c.relowner)::text AS owner, "
                "COALESCE(r.rolsuper, true) AS is_super, "
                "COALESCE((SELECT pg_has_role(mr.oid, c.relowner, 'USAGE') "
                "FROM pg_catalog.pg_roles mr WHERE mr.rolname = $1), false) AS has_usage "
                "FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "LEFT JOIN pg_catalog.pg_roles r ON r.oid = c.relowner "
                "WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'",
            )
            self.assertEqual(cfg['bootstrapAllowedRelOwners'], ['control', 'web_mig'])
            self.assertEqual(cfg['existingAllowedRelOwners'], ['web_mig'])
            self.assertEqual(cfg['managedRoles'], ['app', 'web_app'])
            self.assertEqual(cfg['controlRoles'], ['control', 'init', 'migrate', 'reader', 'web_mig'])
            self.assertTrue(set(cfg['managedRoles']).isdisjoint(cfg['controlRoles']))
            self.assertEqual(cfg['appUser'], 'web_app')
            run_cmd = list(cmd[:-1]) + [js.replace('/app/packages/database', str(app_db))]
            proc = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

        # Claude R12 P1-1: removing ::text[] (name[] OID 1003 raw wire string "{...}") must fail closed before pnpm
        with TemporaryDirectory() as td_oid:
            root = Path(td_oid) / 'root'
            root.mkdir()
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(
                td_oid, {'dbs': {
                    'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                    'web': {'comment': 'mega2:website-db-init:demo:web',
                            'owner': 'control',
                            'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                    'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                            'dbCreate': ['web_mig'],
                            'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                            'web_mig': {'usage': True, 'create': True}},
                            'defaultAcl': list(std_default_acl)},
                }}
            )
            rendered = sm.render(root, model, env_map, vals, verified={'absent_dbs': [], 'website_db_oid': 16400})
            cmd = rendered['services']['website-db-init']['command']
            js = cmd[-1]
            b64 = js.split("Buffer.from('", 1)[1].split("', 'base64')", 1)[0]
            cfg_mut = json.loads(base64.b64decode(b64).decode('utf-8'))
            cfg_mut['checkDbSql'] = cfg_mut['checkDbSql'].replace('::text[]', '')
            b64_mut = base64.b64encode(json.dumps(cfg_mut, separators=(',', ':')).encode('utf-8')).decode('ascii')
            js_mut = js.replace(b64, b64_mut).replace('/app/packages/database', str(app_db))
            proc = subprocess.run(list(cmd[:-1]) + [js_mut], env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc.stderr)
            self.assertFalse(pnpm_log.exists())

        # Codex R12 P1-1: inferred website owner passed via verified['website_controls'] is also enforced in container
        with TemporaryDirectory() as td_own:
            root = Path(td_own) / 'root'
            root.mkdir()
            pg_own = {'nologinRoles': ['webowner'], 'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': list(std_default_acl)},
            }}
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td_own, pg_own)
            verified_own = {
                'absent_dbs': [],
                'website_db_oid': 16400,
                'website_controls': ['control', 'init', 'migrate', 'reader', 'web_mig', 'webowner'],
                'website_allowed_connect': ['app', 'control', 'init', 'migrate', 'reader', 'web_app', 'web_mig', 'webowner'],
            }
            rendered = sm.render(root, model, env_map, vals, verified=verified_own)
            cmd = rendered['services']['website-db-init']['command']
            proc = subprocess.run(list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))],
                                  env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc.stderr)
            self.assertFalse(pnpm_log.exists())
            pg_own['dbs']['web']['acl'].append('webowner=c/control')
            state_file.write_text(json.dumps(pg_own), encoding='utf-8')
            proc2 = subprocess.run(list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))],
                                   env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

    def test_dl85_install_external_from_state_passes_verified_absent_dbs_to_render(self):
        # Claude R11 P2-3: install_external_from_state must thread verified['absent_dbs'] into live Compose expectAbsent
        from deploy_local.py import config_loader
        vals_extra = {
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo85',
            'deployment.non_interactive': 'true',
            'database.mode': 'external',
            'database.external_prebuilt': 'false',
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        }
        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {
            'services': {
                'postgres': {'image': 'postgres:18'},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'mega2:1', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:pw@postgres:5432/mega2'}},
                'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]},
                'megaui-collab': {'image': 'collab:1'},
                'megaui-next': {'image': 'megaui:1', 'environment': {'NEXT_PUBLIC_DUMMY': '1'}},
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
        }
        for web_is_absent in (True, False):
            with self.subTest(web_is_absent=web_is_absent), TemporaryDirectory() as td:
                tmp = Path(td)
                deploy_dir = tmp / 'deploy'
                compose_f = tmp / 'megaui.json'
                compose_f.write_text(json.dumps(model), encoding='utf-8')
                cat = Catalog()
                cat.roles['web_app'] = dict(cat.roles['app'], role='web_app')
                cat.roles['web_mig'] = dict(cat.roles['migrate'], role='web_mig')
                cat.roles['init'] = dict(cat.roles['reader'], role='init', create_db=True)
                cat.members.append(dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False))
                cat.members.append(dict(member='init', parent='control', admin=False, inherit=False, set_option=True))
                cat.dbs['main']['direct'] = ['control', 'reader', 'migrate', 'init', 'web_mig', 'app']
                if not web_is_absent:
                    cat.dbs['web'] = dict(cat.dbs['main'], db='web',
                                          direct=['control', 'reader', 'migrate', 'init', 'web_mig', 'web_app'])
                    cat.acls['web'] = [{'schema': 'public', 'nspacl': ['web_app=UC/control', 'web_mig=UC/control'],
                                        'relname': None, 'relacl': None, 'owner': None}]
                    cat.default_acls['web'] = [
                        {'role': 'web_mig', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/web_mig']},
                        {'role': 'web_mig', 'schema': 'public', 'objtype': 'S', 'acl': ['web_app=rU/web_mig']},
                    ]

                def fake_pg_read(dsn, db, sql, params=()):
                    if sql == 'SELECT current_database()':
                        if web_is_absent and db == 'web':
                            raise sm.Refusal('PROBE_FAILED')
                        return [{'current_database': db}]
                    if 'pg_database WHERE datname = ANY' in sql:
                        return [] if web_is_absent else [{'datname': 'web'}]
                    return cat(dsn, db, sql, params)

                def fake_quiet(cmd, payload='', env=None):
                    if cmd[:2] == ['docker', 'compose'] and '--format' in cmd:
                        return json.dumps(model)
                    return ''

                cli_ops = [
                    ('cli_flag', ('deployment.non_interactive', True)),
                    ('cli_flag', ('deployment.mode', 'megaui')),
                    ('set', 'deployment.project_name=demo85'),
                    ('set', 'database.mode=external'),
                    ('set', 'database.external_prebuilt=false'),
                    ('set', f'compose.file={compose_f}'),
                ]
                for key, val in {**external_values(), **vals_extra}.items():
                    if key.startswith('database.external_') and key.endswith('_url'):
                        sf = tmp / f'{key.split(".")[-1]}.dsn'
                        sf.write_text(val + '\n', encoding='utf-8')
                        sf.chmod(0o600)
                        cli_ops.append(('secret-file', f'{key}={sf}'))
                st_obj = config_loader.load_state(
                    environ={'HOME': str(tmp), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
                    cli_ops=cli_ops,
                )
                bindir = tmp / 'bin'
                bindir.mkdir()
                (bindir / 'docker').write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
                (bindir / 'docker').chmod(0o755)
                with patch.dict(os.environ, {'PATH': f'{bindir}:{os.environ.get("PATH", "")}'}), \
                        patch.object(sm, 'pg_read', side_effect=fake_pg_read), \
                        patch.object(sm, 'quiet', side_effect=fake_quiet), \
                        patch.object(sm, 'inspect_volumes', return_value=False):
                    sm.install_external_from_state(st_obj)
                live_compose = json.loads((deploy_dir / 'secrets' / 'demo85' / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
                js = live_compose['services']['website-db-init']['command'][-1]
                b64 = js.split("Buffer.from('", 1)[1].split("', 'base64')", 1)[0]
                cfg = json.loads(base64.b64decode(b64).decode('utf-8'))
                self.assertIs(cfg['expectAbsent'], web_is_absent)

    def test_dl85_literal_role_named_public_does_not_bypass_sql_public(self):
        # Codex R12 P1-2 & Claude R12 P1-1: grantee=0 (SQL PUBLIC) is tracked separately from any real role literally named "PUBLIC"
        vals = dict(external_values(), **{
            'database.external_export_url': 'postgres://PUBLIC:test@pg.invalid/main',
        })
        p_pub = sm.external_plan(vals, 'storage-only')
        c = Catalog()
        c.roles['PUBLIC'] = dict(c.roles.pop('reader'), role='PUBLIC', oid=16398)

        # 1) SQL PUBLIC has CONNECT (public_connect=True) while role "PUBLIC" (oid 16398) does NOT -> must refuse!
        c_sql_pub = copy.deepcopy(c)
        c_sql_pub.dbs['main'].update(
            public_connect=True,
            direct_oids=[16385, 16387, 16390],
            grantee_oids=[16385, 16387, 16390],
        )
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_DIRECT_CONNECT_REQUIRED'):
            sm.role_precheck(p_pub, c_sql_pub)

        # 2) SQL PUBLIC closed (public_connect=False) while role "PUBLIC" (oid 16398) has direct CONNECT -> passes!
        c_ok = copy.deepcopy(c)
        c_ok.dbs['main'].update(
            public_connect=False,
            direct_oids=[16385, 16387, 16390, 16398],
            grantee_oids=[16385, 16387, 16390, 16398],
        )
        res = sm.role_precheck(p_pub, c_ok)
        self.assertIn('PUBLIC', res['control_and_migrator_roles'])

        # 3) When a managed role is literally named "PUBLIC" (oid 16398), cluster-default SQL PUBLIC CONNECT on B passes
        vals_mgr_pub = dict(external_values(), **{
            'database.external_mega2_url': 'postgres://PUBLIC:test@pg.invalid/main',
        })
        p_mgr_pub = sm.external_plan(vals_mgr_pub, 'storage-only')
        c_b_sql_pub = Catalog()
        c_b_sql_pub.roles['PUBLIC'] = dict(c_b_sql_pub.roles.pop('app'), role='PUBLIC', oid=16390)
        c_b_sql_pub.roles['b_app'] = dict(c_b_sql_pub.roles['PUBLIC'], role='b_app', oid=16399)
        c_b_sql_pub.members = [dict(member='control', parent='PUBLIC', admin=True, inherit=False, set_option=False)]
        c_b_sql_pub.dbs['main'].update(
            public_connect=False,
            direct_oids=[16385, 16386, 16387, 16390],
            grantee_oids=[16385, 16386, 16387, 16390],
        )
        c_b_sql_pub.dbs['B'].update(
            owner='b_app',
            acl=['=c/b_app', 'b_app=CTc/b_app'],
            public_connect=True,
            direct_oids=[16399],
            grantee_oids=[16399],
        )
        self.assertEqual(sm.role_precheck(p_mgr_pub, c_b_sql_pub)['managed_roles'], ['PUBLIC'])

        # 4) Actual role "PUBLIC" (oid 16390) granted on B -> fails B isolation
        c_b_role_pub = copy.deepcopy(c_b_sql_pub)
        c_b_role_pub.dbs['B'].update(
            acl=['"PUBLIC"=c/b_app', 'b_app=CTc/b_app'],
            public_connect=False,
            direct_oids=[16390, 16399],
            grantee_oids=[16390, 16399],
        )
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(p_mgr_pub, c_b_role_pub)

        # 5) Container website-db-init checkDbSql also keeps SQL PUBLIC separate from role "PUBLIC"
        vals_web = dict(vals, **{
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo',
            'database.mode': 'external',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}
        plan_w = sm.external_plan(vals_web, 'megaui')
        env_w = sm.external_env(plan_w, {})

        with TemporaryDirectory() as td:
            root = Path(td) / 'root'
            root.mkdir()
            pg_st = {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['=c/control', 'control=CTc/control', 'init=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': [
                            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
                        ]},
            }}
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td, pg_st)
            rendered = sm.render(root, model, env_w, vals_web, verified={'absent_dbs': [], 'website_db_oid': 16400})
            cmd = rendered['services']['website-db-init']['command']
            run_cmd = list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))]
            proc_bad = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(proc_bad.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc_bad.stderr)
            self.assertFalse(pnpm_log.exists())

            pg_st['dbs']['web']['acl'] = [
                '"PUBLIC"=c/control', 'control=CTc/control', 'init=c/control',
                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control',
            ]
            state_file.write_text(json.dumps(pg_st), encoding='utf-8')
            proc_ok = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

    def test_dl85_existing_website_db_schema_privs_and_owner_parity(self):
        # Codex R13 P2-1 & Claude R13 P2-1/P2-2: preflight enforces schema USAGE, CREATE for web_app, web_mig,
        # and optional database.external_object_owner_role BEFORE publish; container enforces webowner schemaPrivs too.
        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo85',
            'database.mode': 'external',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
            'database.external_object_owner_role': 'webowner',
        })
        cat = Catalog()
        cat.roles['web_app'] = dict(cat.roles['app'], role='web_app')
        cat.roles['web_mig'] = dict(cat.roles['migrate'], role='web_mig')
        cat.roles['init'] = dict(cat.roles['reader'], role='init', create_db=True)
        cat.roles['webowner'] = dict(cat.roles['app'], role='webowner', login=False)
        cat.members.extend([
            dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False),
            dict(member='web_mig', parent='webowner', admin=False, inherit=True, set_option=False),
        ])
        direct_all = ['control', 'reader', 'migrate', 'init', 'web_mig', 'web_app', 'webowner']
        cat.dbs['main']['direct'] = list(direct_all) + ['app']
        cat.dbs['web'] = dict(cat.dbs['main'], db='web', direct=list(direct_all))
        cat.acls['web'] = [{'schema': 'public', 'nspacl': ['web_app=UC/control', 'web_mig=UC/control', 'webowner=UC/control'],
                            'relname': None, 'relacl': None, 'owner': None}]
        cat.default_acls['web'] = [
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/web_mig']},
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'S', 'acl': ['web_app=rU/web_mig']},
            {'role': 'webowner', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/webowner']},
            {'role': 'webowner', 'schema': 'public', 'objtype': 'S', 'acl': ['web_app=rU/webowner']},
        ]

        def ok_read(dsn, db, sql, params=()):
            if sql == 'SELECT current_database()':
                return [{'current_database': db}]
            return cat(dsn, db, sql, params)

        bad_priv_cases = (
            ('web_app_no_usage', {'web_app': {'usage': False, 'create': True},
                                  'web_mig': {'usage': True, 'create': True},
                                  'webowner': {'usage': True, 'create': True}}),
            ('web_mig_no_usage', {'web_app': {'usage': True, 'create': True},
                                  'web_mig': {'usage': False, 'create': True},
                                  'webowner': {'usage': True, 'create': True}}),
            ('web_mig_no_create', {'web_app': {'usage': True, 'create': True},
                                   'web_mig': {'usage': True, 'create': False},
                                   'webowner': {'usage': True, 'create': True}}),
            ('webowner_no_usage', {'web_app': {'usage': True, 'create': True},
                                   'web_mig': {'usage': True, 'create': True},
                                   'webowner': {'usage': False, 'create': True}}),
            ('webowner_no_create', {'web_app': {'usage': True, 'create': True},
                                    'web_mig': {'usage': True, 'create': True},
                                    'webowner': {'usage': True, 'create': False}}),
        )
        for label, sp_map in bad_priv_cases:
            with self.subTest(preflight_case=label):
                cat.schema_privs['web'] = sp_map
                with patch.object(sm, 'pg_read', side_effect=ok_read), \
                     patch.object(sm, 'publish', side_effect=AssertionError('must not publish')):
                    with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_SCHEMA_PRIV_REQUIRED$'):
                        sm.verify_external(vals)

        cat.schema_privs['web'] = {
            'web_app': {'usage': True, 'create': True},
            'web_mig': {'usage': True, 'create': True},
            'webowner': {'usage': True, 'create': True},
        }
        with patch.object(sm, 'pg_read', side_effect=ok_read):
            verified = sm.verify_external(vals)
        self.assertEqual(verified['absent_dbs'], [])

        # Container parity with explicit database.external_object_owner_role='webowner'
        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}
        env_w = sm.external_env(verified, {})

        with TemporaryDirectory() as td:
            root = Path(td) / 'root'
            root.mkdir()
            pg_st = {'nologinRoles': ['webowner'], 'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control', 'webowner=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True},
                                        'webowner': {'usage': False, 'create': False}},
                        'defaultAcl': [
                            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
                            {'by': 'web_mig', 'forRole': 'webowner', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                            {'by': 'web_mig', 'forRole': 'webowner', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
                        ]},
            }}
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td, pg_st)
            rendered = sm.render(root, model, env_w, vals, verified=verified)
            cmd = rendered['services']['website-db-init']['command']
            run_cmd = list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))]

            proc_bad = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(proc_bad.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc_bad.stderr)
            self.assertFalse(pnpm_log.exists())

            pg_st['dbs']['web']['schemaPrivs']['webowner'] = {'usage': True, 'create': True}
            state_file.write_text(json.dumps(pg_st), encoding='utf-8')
            proc_ok = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

    def test_dl85_prebuilt_true_allows_app_owned_website_tables(self):
        # Claude R14 P2-1: when external_prebuilt=True, existing website relation owners are NOT inferred into controls.
        vals_pre = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'database.external_prebuilt': True,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
        })
        cat = Catalog()
        cat.roles['web_app'] = dict(cat.roles['app'], role='web_app')
        cat.roles['legacy_own'] = dict(cat.roles['app'], role='legacy_own', login=False)
        cat.members.append(dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False))
        cat.dbs['main']['direct'] = ['control', 'reader', 'migrate', 'app']
        cat.dbs['web'] = dict(cat.dbs['main'], db='web', direct=['control', 'reader', 'migrate', 'web_app'])
        cat.acls['web'] = [
            {'schema': 'public', 'nspacl': ['web_app=UC/control'], 'relname': 'repo',
             'relacl': ['web_app=rw/web_app'], 'owner': 'web_app'},
            {'schema': 'public', 'nspacl': None, 'relname': 'legacy_tbl',
             'relacl': ['web_app=rw/legacy_own'], 'owner': 'legacy_own'},
        ]
        def fake_read(dsn, db, sql, params=()):
            if sql == 'SELECT current_database()':
                return [{'current_database': db}]
            return cat(dsn, db, sql, params)

        with patch.object(sm, 'pg_read', side_effect=fake_read):
            res_pre = sm.verify_external(vals_pre)
        self.assertEqual(res_pre['role_precheck']['managed_roles'], ['app', 'web_app'])

        # Same app-owned website table under external_prebuilt=False still refuses EXTERNAL_PG_ROLE_OVERLAP
        vals_np = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        cat_np = copy.deepcopy(cat)
        cat_np.roles['web_mig'] = dict(cat_np.roles['migrate'], role='web_mig')
        cat_np.roles['init'] = dict(cat_np.roles['reader'], role='init', create_db=True)
        cat_np.dbs['main']['direct'] = ['control', 'reader', 'migrate', 'init', 'web_mig', 'app']
        cat_np.dbs['web']['direct'] = ['control', 'reader', 'migrate', 'init', 'web_mig', 'web_app']
        cat_np.acls['web'] = [
            {'schema': 'public', 'nspacl': ['web_app=UC/control', 'web_mig=UC/control'],
             'relname': 'repo', 'relacl': ['web_app=rw/web_app'], 'owner': 'web_app'},
        ]
        with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                [{'current_database': db}] if sql == 'SELECT current_database()' else cat_np(dsn, db, sql, params))):
            with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_ROLE_OVERLAP$'):
                sm.verify_external(vals_np)

    def test_dl85_b_isolation_sample1_only_active_session_refused(self):
        # Claude R14 P2-3: managed-role session on B visible only on the 1st DB read must still fail closed.
        c = Catalog()
        db_reads = [0]
        def active_sample1_only(cat, dsn, db, sql):
            db_reads[0] += 1
            if db_reads[0] == 1:
                cat.dbs['B']['active'] = ['app']
            else:
                cat.dbs['B']['active'] = []
        c.hooks['DB'] = active_sample1_only
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_SHARED_ROLE$'):
            sm.role_precheck(self.plan, c)

    def test_dl85_default_acl_preimage_and_drift(self):
        c = Catalog()
        sample_row = {'role': 'migrate', 'schema': 'public', 'objtype': 'r', 'acl': ['app=arwd/migrate']}
        c.default_acls['main'] = [sample_row]
        res = sm.role_precheck(self.plan, c)
        self.assertEqual(res['external_pg_lock_state']['orig_default_acl'], {'main': [sample_row]})

        c_drift = Catalog()
        reads = [0]
        def mutate_default_acl(cat, dsn, db, sql):
            reads[0] += 1
            if reads[0] == 2:
                cat.default_acls['main'] = [sample_row]
        c_drift.hooks['DEFAULT_ACL'] = mutate_default_acl
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            sm.role_precheck(self.plan, c_drift)

    def test_dl85_explicit_owner_default_privileges_and_node_exec(self):
        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}

        for owner_login in (False, True):
            with self.subTest(owner_login=owner_login):
                vals = dict(external_values(), **{
                    'deployment.mode': 'megaui',
                    'deployment.project_name': 'demo',
                    'database.mode': 'external',
                    'database.external_prebuilt': False,
                    'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
                    'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
                    'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
                    'database.external_object_owner_role': 'webowner',
                })
                cat = Catalog()
                cat.roles['web_app'] = dict(cat.roles['app'], role='web_app')
                cat.roles['web_mig'] = dict(cat.roles['migrate'], role='web_mig')
                cat.roles['webowner'] = dict(cat.roles['migrate'], role='webowner', login=owner_login)
                cat.roles['init'] = dict(cat.roles['reader'], role='init', create_db=True)
                cat.members.append(dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False))
                cat.members.append(dict(member='control', parent='webowner', admin=True, inherit=False, set_option=False))
                cat.members.append(dict(member='web_mig', parent='webowner', admin=False, inherit=True, set_option=True))
                cat.members.append(dict(member='init', parent='control', admin=False, inherit=False, set_option=True))
                cat.dbs['main']['direct'] = ['control', 'reader', 'migrate', 'init', 'web_mig', 'webowner', 'app']

                def run_read(dsn, db, sql, params=(), _cat=cat):
                    if sql == 'SELECT current_database()':
                        if db == 'web':
                            raise sm.Refusal('PROBE_FAILED')
                        return [{'current_database': db}]
                    if 'pg_database WHERE datname = ANY' in sql:
                        return []
                    return _cat(dsn, db, sql, params)

                with patch.object(sm, 'pg_read', side_effect=run_read):
                    verified = sm.verify_external(vals)
                self.assertEqual(verified['absent_dbs'], ['web'])
                if owner_login:
                    self.assertNotIn('webowner', verified['website_controls'])
                    self.assertIn('webowner', verified['website_managed_roles'])
                else:
                    self.assertIn('webowner', verified['website_controls'])
                    self.assertNotIn('webowner', verified['website_managed_roles'])

                expected_connect = set(verified['website_controls']) | {'web_app'}
                with TemporaryDirectory() as td:
                    root = Path(td) / 'root'
                    root.mkdir()
                    app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(
                        td, {
                            'connLimits': {'init': 1, 'web_mig': 1, 'web_app': 1},
                            'nologinRoles': [] if owner_login else ['webowner'],
                            'dbs': {'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}}},
                        }
                    )
                    rendered = sm.render(root, model, sm.external_env(verified, {}), vals, verified=verified)
                    cmd = rendered['services']['website-db-init']['command']
                    run_cmd = list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))]
                    proc = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

                    grant_connect_sqls = [
                        json.loads(ln)[2] for ln in sql_log.read_text(encoding='utf-8').splitlines()
                        if 'GRANT CONNECT ON DATABASE' in ln
                    ]
                    self.assertEqual(len(grant_connect_sqls), 1)
                    if owner_login:
                        self.assertNotIn('"webowner"', grant_connect_sqls[0])
                    else:
                        self.assertIn('"webowner"', grant_connect_sqls[0])

                    st_web = json.loads(state_file.read_text(encoding='utf-8'))['dbs']['web']
                    acl_grantees = {entry.split('=', 1)[0] for entry in st_web['acl']}
                    self.assertEqual(acl_grantees, expected_connect)
                    seen_pairs = {(d['forRole'], d['kind'], d['to']) for d in st_web['defaultAcl']}
                    self.assertEqual(seen_pairs, {
                        ('control', 'TABLES', 'web_app'),
                        ('control', 'SEQUENCES', 'web_app'),
                        ('web_mig', 'TABLES', 'web_app'),
                        ('web_mig', 'SEQUENCES', 'web_app'),
                        ('webowner', 'TABLES', 'web_app'),
                        ('webowner', 'SEQUENCES', 'web_app'),
                    })

                    # Persisted absent-mode retry (expectAbsent=True) must succeed with the strictly
                    # documented grants (verified controls + web_app, omitting LOGIN webowner).
                    pnpm_log.write_text('', encoding='utf-8')
                    retry_proc = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
                    self.assertEqual(retry_proc.returncode, 0, retry_proc.stderr)
                    self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

                    if owner_login:
                        # Extra webowner CONNECT on persisted absent-mode retry must fail closed.
                        state_doc = json.loads(state_file.read_text(encoding='utf-8'))
                        state_doc['dbs']['web']['acl'].append('webowner=c/control')
                        state_file.write_text(json.dumps(state_doc), encoding='utf-8')
                        pnpm_log.write_text('', encoding='utf-8')
                        bad_retry = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
                        self.assertNotEqual(bad_retry.returncode, 0)
                        self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', bad_retry.stderr)
                        self.assertEqual(pnpm_log.read_text(encoding='utf-8'), '')

    def test_dl85_role_precheck_batches_psql_sessions_and_latency(self):
        cat = Catalog()
        spawn_log = []
        def fake_psql(dsn, db, sql, params=()):
            spawn_log.append((db, sql))
            self.assertTrue(sql.startswith(('BEGIN READ ONLY;', 'BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY;')))
            self.assertIn('ROLLBACK;', sql)
            self.assertNotIn('COMMIT;', sql)
            if "'__dl85_batch__', true" in sql:
                if db == 'postgres':
                    return json.dumps({
                        'roles': cat(dsn, db, sm.ROLE_SQL),
                        'members': cat(dsn, db, sm.MEMBER_SQL),
                        'dbs': cat(dsn, db, sm.DB_SQL),
                    })
                return json.dumps({
                    'acl': cat(dsn, db, sm.ACL_SQL),
                    'default_acl': cat(dsn, db, sm.DEFAULT_ACL_SQL),
                })
            inner = sql.split("SELECT COALESCE(json_agg(q),'[]') FROM (", 1)[1].rsplit(") q; ROLLBACK;", 1)[0]
            return json.dumps(cat(dsn, db, inner, params))

        t0 = time.monotonic()
        with patch.object(sm, 'psql', side_effect=fake_psql):
            res_storage = sm.role_precheck(self.plan, sm.pg_read)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertEqual(len(spawn_log), 5)
        self.assertLess(elapsed_ms, 150.0)
        self.assertIn('orig_default_acl', res_storage['external_pg_lock_state'])

        cat.roles['web_app'] = dict(cat.roles['app'], role='web_app')
        cat.roles['web_mig'] = dict(cat.roles['migrate'], role='web_mig')
        cat.members.append(dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False))
        cat.dbs['main']['direct'] = ['control', 'reader', 'migrate', 'web_mig', 'app']
        cat.dbs['web'] = dict(cat.dbs['main'], db='web', direct=['control', 'reader', 'migrate', 'web_mig', 'web_app'])
        cat.default_acls['web'] = [
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/web_mig']},
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'S', 'acl': ['web_app=rU/web_mig']},
        ]
        p_web = sm.external_plan(dict(external_values(), **{
            'deployment.mode': 'megaui',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://control:test@pg.invalid/postgres',
        }), 'megaui')
        spawn_log.clear()
        with patch.object(sm, 'psql', side_effect=fake_psql):
            res_web = sm.role_precheck(p_web, sm.pg_read)
        self.assertLessEqual(len(spawn_log), 10)
        self.assertEqual(sorted(res_web['external_pg_lock_state']['orig_default_acl']), ['main', 'web'])

    def test_dl85_interrupted_bootstrap_missing_default_privs_blocked(self):
        # Codex R16 P1: if DB creation/schema grant succeeded before interruption without default DML grants,
        # both bootstrap retry (expectAbsent=True) AND fresh installer rerun (expectAbsent=False) block before pnpm.
        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo',
            'database.mode': 'external',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}
        plan_obj = sm.external_plan(vals, 'megaui')
        env_map = sm.external_env(plan_obj, {})

        partial_tables_only = [
            {'by': 'control', 'forRole': 'control', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
            {'by': 'control', 'forRole': 'control', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
        ]
        repaired_defaults = partial_tables_only + [
            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
        ]

        # 1) Bootstrap retry (absent_dbs=['web']) with no default grants OR missing sequence grant -> 0 pnpm calls until repaired
        for label, d_acl in (('no_default_grants', []), ('missing_sequence_default', partial_tables_only)):
            with self.subTest(bootstrap_retry=label), TemporaryDirectory() as td:
                root = Path(td) / 'root'
                root.mkdir()
                pg_st = {'dbs': {
                    'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                    'web': {'comment': 'mega2:website-db-init:demo:web',
                            'owner': 'control',
                            'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                    'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                            'dbCreate': ['web_mig'],
                            'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                            'web_mig': {'usage': True, 'create': True}},
                            'defaultAcl': list(d_acl)},
                }}
                app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td, pg_st)
                rendered = sm.render(root, model, env_map, vals, verified={'absent_dbs': ['web']})
                cmd = rendered['services']['website-db-init']['command']
                run_cmd = list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))]
                proc_bad = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
                self.assertNotEqual(proc_bad.returncode, 0)
                self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc_bad.stderr)
                self.assertFalse(pnpm_log.exists())

                pg_st['dbs']['web']['defaultAcl'] = list(repaired_defaults)
                state_file.write_text(json.dumps(pg_st), encoding='utf-8')
                proc_ok = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
                self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
                self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

        # 2) Fresh installer rerun reclassifying web as existing: preflight refuses EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED,
        #    and even under expectAbsent=False container wrapper also blocks until default grants are repaired.
        cat = Catalog()
        cat.roles['web_app'] = dict(cat.roles['app'], role='web_app')
        cat.roles['web_mig'] = dict(cat.roles['migrate'], role='web_mig')
        cat.roles['init'] = dict(cat.roles['reader'], role='init', create_db=True)
        cat.members.append(dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False))
        cat.members.append(dict(member='init', parent='control', admin=False, inherit=False, set_option=True))
        direct_all = ['control', 'reader', 'migrate', 'init', 'web_mig', 'web_app']
        cat.dbs['main']['direct'] = list(direct_all) + ['app']
        cat.dbs['web'] = dict(cat.dbs['main'], db='web', direct=list(direct_all))
        cat.acls['web'] = [{'schema': 'public', 'nspacl': ['web_app=UC/control', 'web_mig=UC/control'],
                            'relname': None, 'relacl': None, 'owner': None}]
        for label, d_rows in (
            ('empty_default_acl', []),
            ('tables_only_missing_seq', [{'role': 'web_mig', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/web_mig']}]),
        ):
            with self.subTest(fresh_rerun=label):
                cat.default_acls['web'] = d_rows
                with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                        [{'current_database': db}] if sql == 'SELECT current_database()' else cat(dsn, db, sql, params))):
                    with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED$'):
                        sm.verify_external(vals)

        cat.default_acls['web'] = [
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/web_mig']},
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'S', 'acl': ['web_app=rU/web_mig']},
        ]
        with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                [{'current_database': db}] if sql == 'SELECT current_database()' else cat(dsn, db, sql, params))):
            verified_ok = sm.verify_external(vals)
        self.assertEqual(verified_ok['absent_dbs'], [])

        with TemporaryDirectory() as td_ex:
            root = Path(td_ex) / 'root'
            root.mkdir()
            pg_st = {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': []},
            }}
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td_ex, pg_st)
            rendered = sm.render(root, model, env_map, vals, verified=verified_ok)
            cmd = rendered['services']['website-db-init']['command']
            run_cmd = list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))]
            proc_bad = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(proc_bad.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc_bad.stderr)
            self.assertFalse(pnpm_log.exists())

            pg_st['dbs']['web']['defaultAcl'] = [
                {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
            ]
            state_file.write_text(json.dumps(pg_st), encoding='utf-8')
            proc_ok = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

    def test_dl85_default_privs_global_schema_and_non_inherit_role_parity(self):
        # Codex R17 P1-1: preflight and startup enforce identical public-schema and effective USAGE membership rules.
        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo',
            'database.mode': 'external',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}
        env_map = sm.external_env(sm.external_plan(vals, 'megaui'), {})

        def make_cat():
            c = Catalog()
            c.roles['web_app'] = dict(c.roles['app'], role='web_app')
            c.roles['web_mig'] = dict(c.roles['migrate'], role='web_mig')
            c.roles['init'] = dict(c.roles['reader'], role='init', create_db=True)
            c.members.append(dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False))
            c.members.append(dict(member='init', parent='control', admin=False, inherit=False, set_option=True))
            direct_all = ['control', 'reader', 'migrate', 'init', 'web_mig', 'web_app']
            c.dbs['main']['direct'] = list(direct_all) + ['app']
            c.dbs['web'] = dict(c.dbs['main'], db='web', direct=list(direct_all))
            c.acls['web'] = [{'schema': 'public', 'nspacl': ['web_app=UC/control', 'web_mig=UC/control'],
                               'relname': None, 'relacl': None, 'owner': None}]
            return c

        # 1) Global defaults (schema == '' / defaclnamespace = 0) without public-specific rows must fail both stages
        c_global = make_cat()
        c_global.default_acls['web'] = [
            {'role': 'web_mig', 'schema': '', 'objtype': 'r', 'acl': ['web_app=arwd/web_mig']},
            {'role': 'web_mig', 'schema': '', 'objtype': 'S', 'acl': ['web_app=rU/web_mig']},
        ]
        with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                [{'current_database': db}] if sql == 'SELECT current_database()' else c_global(dsn, db, sql, params))):
            with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED$'):
                sm.verify_external(vals)

        with TemporaryDirectory() as td_glob:
            root = Path(td_glob) / 'root'
            root.mkdir()
            pg_st = {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': [
                            {'by': 'web_mig', 'forRole': 'web_mig', 'schema': '', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                            {'by': 'web_mig', 'forRole': 'web_mig', 'schema': '', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
                        ]},
            }}
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td_glob, pg_st)
            rendered = sm.render(root, model, env_map, vals, verified={'absent_dbs': [], 'website_db_oid': 16400})
            cmd = rendered['services']['website-db-init']['command']
            run_cmd = list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))]
            proc_glob = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(proc_glob.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc_glob.stderr)
            self.assertFalse(pnpm_log.exists())

        # 2) Non-inheriting web_app -> web_dml (inherit=False, set_option=False) must fail both preflight & startup
        c_noninh = make_cat()
        c_noninh.roles['web_dml'] = dict(c_noninh.roles['app'], role='web_dml', login=False)
        c_noninh.members.append(dict(member='web_app', parent='web_dml', admin=False, inherit=False, set_option=False))
        c_noninh.default_acls['web'] = [
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'r', 'acl': ['web_dml=arwd/web_mig']},
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'S', 'acl': ['web_dml=rU/web_mig']},
        ]
        with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                [{'current_database': db}] if sql == 'SELECT current_database()' else c_noninh(dsn, db, sql, params))):
            with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED$'):
                sm.verify_external(vals)

        with TemporaryDirectory() as td_noninh:
            root = Path(td_noninh) / 'root'
            root.mkdir()
            pg_st = {
                'usageMemberships': [],
                'dbs': {
                    'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                    'web': {'comment': 'mega2:website-db-init:demo:web',
                            'owner': 'control',
                            'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                    'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                            'dbCreate': ['web_mig'],
                            'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                            'web_mig': {'usage': True, 'create': True}},
                            'defaultAcl': [
                                {'by': 'web_mig', 'forRole': 'web_mig', 'schema': 'public', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_dml'},
                                {'by': 'web_mig', 'forRole': 'web_mig', 'schema': 'public', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_dml'},
                            ]},
                },
            }
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td_noninh, pg_st)
            rendered = sm.render(root, model, env_map, vals, verified={'absent_dbs': [], 'website_db_oid': 16400})
            cmd = rendered['services']['website-db-init']['command']
            run_cmd = list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))]
            proc_bad = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(proc_bad.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc_bad.stderr)
            self.assertFalse(pnpm_log.exists())

            # Granting inherit=True on web_app -> web_dml satisfies BOTH preflight and startup
            c_noninh.members[-1]['inherit'] = True
            with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                    [{'current_database': db}] if sql == 'SELECT current_database()' else c_noninh(dsn, db, sql, params))):
                verified_inh = sm.verify_external(vals)
            self.assertEqual(verified_inh['absent_dbs'], [])
            pg_st['usageMemberships'] = [['web_app', 'web_dml']]
            state_file.write_text(json.dumps(pg_st), encoding='utf-8')
            proc_ok = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

    def test_dl85_render_forwards_inferred_owners_and_blocks_drift(self):
        # Codex R17 P1-2 & Claude R17 P2-1: render() forwards website_inferred_owners into existingDefaultRoles.
        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo',
            'database.mode': 'external',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        cat = Catalog()
        cat.roles['web_app'] = dict(cat.roles['app'], role='web_app')
        cat.roles['web_mig'] = dict(cat.roles['migrate'], role='web_mig')
        cat.roles['init'] = dict(cat.roles['reader'], role='init', create_db=True)
        cat.roles['webowner'] = dict(cat.roles['app'], role='webowner', login=False)
        cat.members.append(dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False))
        cat.members.append(dict(member='init', parent='control', admin=False, inherit=False, set_option=True))
        cat.members.append(dict(member='web_mig', parent='webowner', admin=False, inherit=True, set_option=False))
        direct_all = ['control', 'reader', 'migrate', 'init', 'web_mig', 'webowner']
        cat.dbs['main']['direct'] = list(direct_all) + ['app']
        cat.dbs['web'] = dict(cat.dbs['main'], db='web', direct=list(direct_all) + ['web_app'])
        cat.acls['web'] = [{'schema': 'public', 'nspacl': ['web_app=UC/control', 'web_mig=UC/control'],
                            'relname': 'repo', 'relacl': ['web_app=rw/webowner'], 'owner': 'webowner'}]
        cat.default_acls['web'] = [
            {'role': r, 'schema': 'public', 'objtype': objt, 'acl': [f'web_app={bits}/{r}']}
            for r in ('web_mig', 'webowner') for objt, bits in (('r', 'arwd'), ('S', 'rU'))
        ]
        with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                [{'current_database': db}] if sql == 'SELECT current_database()' else cat(dsn, db, sql, params))):
            verified = sm.verify_external(vals)
        self.assertEqual(verified['website_inferred_owners'], ['webowner'])

        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}
        env_map = sm.external_env(verified, {})

        with TemporaryDirectory() as td:
            root = Path(td) / 'root'
            root.mkdir()
            rendered = sm.render(root, model, env_map, vals, verified=verified)
            cmd = rendered['services']['website-db-init']['command']
            b64 = cmd[-1].split("Buffer.from('", 1)[1].split("', 'base64')", 1)[0]
            cfg = json.loads(base64.b64decode(b64).decode('utf-8'))
            self.assertEqual(cfg['existingDefaultRoles'], ['web_mig', 'webowner'])

            pg_st = {'nologinRoles': ['webowner'], 'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control', 'webowner=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': [
                            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
                            {'by': 'webowner', 'forRole': 'webowner', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
                        ]},
            }}
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td, pg_st)
            run_cmd = list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))]
            proc_bad = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(proc_bad.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc_bad.stderr)
            self.assertFalse(pnpm_log.exists())

            pg_st['dbs']['web']['defaultAcl'].append(
                {'by': 'webowner', 'forRole': 'webowner', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'}
            )
            state_file.write_text(json.dumps(pg_st), encoding='utf-8')
            proc_ok = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

    def test_dl85_preflight_default_privs_enforced_for_explicit_and_inferred_owners(self):
        # Claude R17 P2-3: explicit and inferred owners missing default grants (with migrator grants intact) must refuse
        base_vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        mig_only_defaults = [
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/web_mig']},
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'S', 'acl': ['web_app=rU/web_mig']},
        ]
        for mode in ('explicit_owner', 'inferred_owner'):
            with self.subTest(mode=mode):
                vals = dict(base_vals)
                cat = Catalog()
                cat.roles['web_app'] = dict(cat.roles['app'], role='web_app')
                cat.roles['web_mig'] = dict(cat.roles['migrate'], role='web_mig')
                cat.roles['init'] = dict(cat.roles['reader'], role='init', create_db=True)
                cat.roles['webowner'] = dict(cat.roles['app'], role='webowner', login=False)
                cat.members.append(dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False))
                cat.members.append(dict(member='init', parent='control', admin=False, inherit=False, set_option=True))
                cat.members.append(dict(member='web_mig', parent='webowner', admin=False, inherit=True, set_option=False))
                direct_all = ['control', 'reader', 'migrate', 'init', 'web_mig', 'webowner']
                cat.dbs['main']['direct'] = list(direct_all) + ['app']
                cat.dbs['web'] = dict(cat.dbs['main'], db='web', direct=list(direct_all) + ['web_app'])
                if mode == 'explicit_owner':
                    vals['database.external_object_owner_role'] = 'webowner'
                    cat.acls['web'] = [{'schema': 'public', 'nspacl': ['web_app=UC/control', 'web_mig=UC/control', 'webowner=UC/control'],
                                        'relname': None, 'relacl': None, 'owner': None}]
                else:
                    cat.acls['web'] = [{'schema': 'public', 'nspacl': ['web_app=UC/control', 'web_mig=UC/control'],
                                        'relname': 'repo', 'relacl': ['web_app=rw/webowner'], 'owner': 'webowner'}]
                cat.default_acls['web'] = list(mig_only_defaults)
                with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                        [{'current_database': db}] if sql == 'SELECT current_database()' else cat(dsn, db, sql, params))):
                    with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED$'):
                        sm.verify_external(vals)

                # Adding only table default (missing sequence default) still refuses; adding sequence passes
                cat.default_acls['web'].append(
                    {'role': 'webowner', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/webowner']}
                )
                with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                        [{'current_database': db}] if sql == 'SELECT current_database()' else cat(dsn, db, sql, params))):
                    with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED$'):
                        sm.verify_external(vals)

                cat.default_acls['web'].append(
                    {'role': 'webowner', 'schema': 'public', 'objtype': 'S', 'acl': ['web_app=rU/webowner']}
                )
                with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                        [{'current_database': db}] if sql == 'SELECT current_database()' else cat(dsn, db, sql, params))):
                    ok = sm.verify_external(vals)
                self.assertEqual(ok['absent_dbs'], [])

    def test_dl85_interrupted_bootstrap_stays_closed_until_acl_completes(self):
        # Codex R18 P1-1: CREATE DATABASE WITH (ALLOW_CONNECTIONS false) keeps web closed across interruptions
        # after CREATE, after ALTER OWNER, or before WITH ALLOW_CONNECTIONS true, blocking retries cleanly.
        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo',
            'database.mode': 'external',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}
        env_map = sm.external_env(sm.external_plan(vals, 'megaui'), {})

        for fail_prefix in (
            'ALTER DATABASE "web" OWNER TO',
            'REVOKE CONNECT ON DATABASE "web" FROM PUBLIC',
            'ALTER DATABASE "web" WITH ALLOW_CONNECTIONS true',
        ):
            with self.subTest(fail_at=fail_prefix), TemporaryDirectory() as td:
                root = Path(td) / 'root'
                root.mkdir()
                app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(
                    td, {'dbs': {'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}}}}
                )
                rendered = sm.render(root, model, env_map, vals, verified={'absent_dbs': ['web']})
                cmd = rendered['services']['website-db-init']['command']
                run_cmd = list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))]

                fail_env = dict(run_env, PG_FAIL_SQL_PREFIX=fail_prefix)
                proc_fail = subprocess.run(run_cmd, env=fail_env, text=True, capture_output=True, check=False)
                self.assertNotEqual(proc_fail.returncode, 0)
                self.assertFalse(pnpm_log.exists())

                st_mid = json.loads(state_file.read_text(encoding='utf-8'))['dbs']['web']
                self.assertFalse(st_mid['allowConnections'])

                # Connecting directly as web_app/stranger must be blocked while allowConnections is false,
                # and retrying the persisted website-db-init wrapper fails closed before drizzle-kit migrate.
                proc_retry = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
                self.assertNotEqual(proc_retry.returncode, 0)
                self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc_retry.stderr)
                self.assertFalse(pnpm_log.exists())

    def test_dl85_recovery_sql_matrix_for_compose_retry_and_installer_rerun(self):
        # Codex R18 P2-2 & Claude R18 P2-1: test all 3 documented DBA recovery cases end-to-end.
        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}

        base_vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo',
            'database.mode': 'external',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })

        def recovered_pg_state(default_roles, *, comment='mega2:website-db-init:demo:web'):
            return {
                'nologinRoles': ['webowner'] if 'webowner' in default_roles else [],
                'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {
                    'comment': comment,
                    'owner': 'control',
                    'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                            'migrate=c/control', 'web_mig=c/control', 'web_app=c/control']
                           + (['webowner=c/control'] if 'webowner' in default_roles else []),
                    'dbCreate': ['web_mig'],
                    'allowConnections': True,
                    'schemaPrivs': {
                        'web_app': {'usage': True, 'create': True},
                        'web_mig': {'usage': True, 'create': True},
                        **({'webowner': {'usage': True, 'create': True}} if 'webowner' in default_roles else {}),
                    },
                    'defaultAcl': [
                        entry
                        for r in default_roles
                        for entry in (
                            {'by': r, 'forRole': r, 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                            {'by': r, 'forRole': r, 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
                        )
                    ],
                },
            }}

        # Case A: compose up retry (expectAbsent=True) fails with migrator-only defaults, passes with migrator + admin
        env_base = sm.external_env(sm.external_plan(base_vals, 'megaui'), {})
        with TemporaryDirectory() as td_a:
            root = Path(td_a) / 'root'
            root.mkdir()
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(
                td_a, recovered_pg_state(('web_mig',))
            )
            rendered = sm.render(root, model, env_base, base_vals, verified={'absent_dbs': ['web']})
            cmd = rendered['services']['website-db-init']['command']
            run_cmd = list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))]
            proc_bad = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(proc_bad.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc_bad.stderr)
            self.assertFalse(pnpm_log.exists())

            state_file.write_text(json.dumps(recovered_pg_state(('web_mig', 'control'))), encoding='utf-8')
            proc_ok = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

        # Case B: configured external_object_owner_role requires owner defaults on BOTH installer preflight rerun and compose retry
        vals_own = dict(base_vals, **{'database.external_object_owner_role': 'webowner'})
        cat_b = Catalog()
        cat_b.roles['web_app'] = dict(cat_b.roles['app'], role='web_app')
        cat_b.roles['web_mig'] = dict(cat_b.roles['migrate'], role='web_mig')
        cat_b.roles['init'] = dict(cat_b.roles['reader'], role='init', create_db=True)
        cat_b.roles['webowner'] = dict(cat_b.roles['app'], role='webowner', login=False)
        cat_b.members.extend([
            dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False),
            dict(member='init', parent='control', admin=False, inherit=False, set_option=True),
            dict(member='web_mig', parent='webowner', admin=False, inherit=True, set_option=False),
        ])
        direct_own = ['control', 'reader', 'migrate', 'init', 'web_mig', 'webowner']
        cat_b.dbs['main']['direct'] = list(direct_own) + ['app']
        cat_b.dbs['web'] = dict(cat_b.dbs['main'], db='web', direct=list(direct_own) + ['web_app'])
        cat_b.acls['web'] = [{'schema': 'public', 'nspacl': ['web_app=UC/control', 'web_mig=UC/control', 'webowner=UC/control'],
                              'relname': None, 'relacl': None, 'owner': None}]
        cat_b.default_acls['web'] = [
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/web_mig']},
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'S', 'acl': ['web_app=rU/web_mig']},
        ]
        with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                [{'current_database': db}] if sql == 'SELECT current_database()' else cat_b(dsn, db, sql, params))):
            with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED$'):
                sm.verify_external(vals_own)

        cat_b.default_acls['web'].extend([
            {'role': 'webowner', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/webowner']},
            {'role': 'webowner', 'schema': 'public', 'objtype': 'S', 'acl': ['web_app=rU/webowner']},
        ])
        with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                [{'current_database': db}] if sql == 'SELECT current_database()' else cat_b(dsn, db, sql, params))):
            verified_own = sm.verify_external(vals_own)
        self.assertEqual(verified_own['absent_dbs'], [])
        env_own = sm.external_env(verified_own, {})

        with TemporaryDirectory() as td_b:
            root = Path(td_b) / 'root'
            root.mkdir()
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(
                td_b, recovered_pg_state(('web_mig', 'control', 'webowner'))
            )
            rendered = sm.render(root, model, env_own, vals_own, verified=verified_own)
            cmd = rendered['services']['website-db-init']['command']
            proc_ok = subprocess.run(
                list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))],
                env=run_env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

        # Case C: fresh installer rerun without owner succeeds with migrator-only defaults + ALLOW_CONNECTIONS true
        cat_c = Catalog()
        cat_c.roles['web_app'] = dict(cat_c.roles['app'], role='web_app')
        cat_c.roles['web_mig'] = dict(cat_c.roles['migrate'], role='web_mig')
        cat_c.roles['init'] = dict(cat_c.roles['reader'], role='init', create_db=True)
        cat_c.members.extend([
            dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False),
            dict(member='init', parent='control', admin=False, inherit=False, set_option=True),
        ])
        direct_c = ['control', 'reader', 'migrate', 'init', 'web_mig']
        cat_c.dbs['main']['direct'] = list(direct_c) + ['app']
        cat_c.dbs['web'] = dict(cat_c.dbs['main'], db='web', direct=list(direct_c) + ['web_app'])
        cat_c.acls['web'] = [{'schema': 'public', 'nspacl': ['web_app=UC/control', 'web_mig=UC/control'],
                              'relname': None, 'relacl': None, 'owner': None}]
        cat_c.default_acls['web'] = [
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/web_mig']},
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'S', 'acl': ['web_app=rU/web_mig']},
        ]
        with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                [{'current_database': db}] if sql == 'SELECT current_database()' else cat_c(dsn, db, sql, params))):
            verified_c = sm.verify_external(base_vals)
        self.assertEqual(verified_c['absent_dbs'], [])
        with TemporaryDirectory() as td_c:
            root = Path(td_c) / 'root'
            root.mkdir()
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(
                td_c, recovered_pg_state(('web_mig',))
            )
            rendered = sm.render(root, model, sm.external_env(verified_c, {}), base_vals, verified=verified_c)
            cmd = rendered['services']['website-db-init']['command']
            proc_ok = subprocess.run(
                list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))],
                env=run_env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

    def test_dl85_partial_default_dml_privs_refused_individually(self):
        # Claude R19 P2-2: omitting any single required table (SELECT/INSERT/UPDATE/DELETE) or sequence (USAGE/SELECT)
        # privilege fails closed at both preflight (EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED) and container startup.
        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo',
            'database.mode': 'external',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        cat = Catalog()
        cat.roles['web_app'] = dict(cat.roles['app'], role='web_app')
        cat.roles['web_mig'] = dict(cat.roles['migrate'], role='web_mig')
        cat.roles['init'] = dict(cat.roles['reader'], role='init', create_db=True)
        cat.members.extend([
            dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False),
            dict(member='init', parent='control', admin=False, inherit=False, set_option=True),
        ])
        direct_all = ['control', 'reader', 'migrate', 'init', 'web_mig']
        cat.dbs['main']['direct'] = list(direct_all) + ['app']
        cat.dbs['web'] = dict(cat.dbs['main'], db='web', direct=list(direct_all) + ['web_app'])
        cat.acls['web'] = [{'schema': 'public', 'nspacl': ['web_app=UC/control', 'web_mig=UC/control'],
                            'relname': None, 'relacl': None, 'owner': None}]

        # 1) Preflight single-bit omissions
        preflight_partials = (
            ('omit_table_select', 'awd', 'rU'),
            ('omit_table_insert', 'rwd', 'rU'),
            ('omit_table_update', 'ard', 'rU'),
            ('omit_table_delete', 'arw', 'rU'),
            ('omit_seq_usage', 'arwd', 'r'),
            ('omit_seq_select', 'arwd', 'U'),
        )
        for label, tbl_bits, seq_bits in preflight_partials:
            with self.subTest(preflight=label):
                cat.default_acls['web'] = [
                    {'role': 'web_mig', 'schema': 'public', 'objtype': 'r', 'acl': [f'web_app={tbl_bits}/web_mig']},
                    {'role': 'web_mig', 'schema': 'public', 'objtype': 'S', 'acl': [f'web_app={seq_bits}/web_mig']},
                ]
                with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                        [{'current_database': db}] if sql == 'SELECT current_database()' else cat(dsn, db, sql, params))):
                    with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED$'):
                        sm.verify_external(vals)

        cat.default_acls['web'] = [
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/web_mig']},
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'S', 'acl': ['web_app=rU/web_mig']},
        ]
        with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                [{'current_database': db}] if sql == 'SELECT current_database()' else cat(dsn, db, sql, params))):
            verified_ok = sm.verify_external(vals)
        env_map = sm.external_env(verified_ok, {})

        # 2) Container single-privilege omissions
        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}
        container_partials = (
            ('omit_table_select', 'INSERT, UPDATE, DELETE', 'USAGE, SELECT'),
            ('omit_table_insert', 'SELECT, UPDATE, DELETE', 'USAGE, SELECT'),
            ('omit_table_update', 'SELECT, INSERT, DELETE', 'USAGE, SELECT'),
            ('omit_table_delete', 'SELECT, INSERT, UPDATE', 'USAGE, SELECT'),
            ('omit_seq_usage', 'SELECT, INSERT, UPDATE, DELETE', 'SELECT'),
            ('omit_seq_select', 'SELECT, INSERT, UPDATE, DELETE', 'USAGE'),
        )
        for label, tbl_privs, seq_privs in container_partials:
            with self.subTest(container=label), TemporaryDirectory() as td:
                root = Path(td) / 'root'
                root.mkdir()
                pg_st = {'dbs': {
                    'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                    'web': {
                        'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'allowConnections': True,
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': [
                            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': tbl_privs, 'kind': 'TABLES', 'to': 'web_app'},
                            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': seq_privs, 'kind': 'SEQUENCES', 'to': 'web_app'},
                        ],
                    },
                }}
                app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td, pg_st)
                rendered = sm.render(root, model, env_map, vals, verified=verified_ok)
                cmd = rendered['services']['website-db-init']['command']
                proc = subprocess.run(
                    list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))],
                    env=run_env, text=True, capture_output=True, check=False,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc.stderr)
                self.assertFalse(pnpm_log.exists())

    def test_dl85_closed_web_db_verify_external_and_maintenance_db_exemption(self):
        # Claude R19 P2-3: installer rerun against an existing closed website target (datallowconn=false) refuses
        # EXTERNAL_PG_BUSINESS_UNREACHABLE before role_precheck runs.
        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        def closed_web_read(dsn, db, sql, params=()):
            if sql == 'SELECT current_database()':
                if db == 'web':
                    raise sm.Refusal('PROBE_FAILED')
                return [{'current_database': db}]
            if 'pg_database WHERE datname = ANY' in sql:
                return [{'datname': 'web'}]
            raise AssertionError(f'Unexpected catalog read after closed DB check: {db} {sql}')

        with patch.object(sm, 'pg_read', side_effect=closed_web_read):
            with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_BUSINESS_UNREACHABLE$'):
                sm.verify_external(vals)

        # Maintenance database 'postgres' exemption: managed-role links on 'postgres' do not trigger SHARED_ROLE
        cat_pg = Catalog()
        cat_pg.dbs['postgres'].update(
            owner='control',
            acl=['control=CTc/control', 'app=c/control'],
            direct=['control', 'app'],
            grantees=['control', 'app'],
            active=['app'],
            dependencies=['app'],
        )
        res_pg = sm.role_precheck(self.plan, cat_pg)
        self.assertEqual(res_pg['managed_roles'], ['app'])

    def test_dl85_datallowconn_on_managed_target_refused_and_bare_create_syntax(self):
        # Codex R20 P2-2: DB_SQL validates d.datallowconn and refuses existing managed targets
        # when datallowconn=false (Sample 1 -> EXTERNAL_PG_BUSINESS_UNREACHABLE,
        # Sample 2 true->false drift -> EXTERNAL_PG_CATALOG_CHANGED), leaving unrelated DBs/absent unaffected.
        cat1 = Catalog()
        cat1.dbs['main']['datallowconn'] = False
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_BUSINESS_UNREACHABLE$'):
            sm.role_precheck(self.plan, cat1)

        cat2 = Catalog()
        db_calls = {'n': 0}

        def flip_main_closed(cat_obj, dsn, db, sql):
            db_calls['n'] += 1
            if db_calls['n'] == 2:
                cat_obj.dbs['main']['datallowconn'] = False

        cat2.hooks['DB'] = flip_main_closed
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            sm.role_precheck(self.plan, cat2)
        self.assertEqual(db_calls['n'], 2)

        # Unrelated DB B with datallowconn=false remains valid.
        cat_b = Catalog()
        cat_b.dbs['B'].update(owner='other', acl=['other=CTc/other'], datallowconn=False,
                             direct=['other'])
        res_b = sm.role_precheck(self.plan, cat_b)
        self.assertEqual(res_b['managed_roles'], ['app'])

        # Claude R20 P2-1: fake pg rejects invalid parenthesized CREATE DATABASE WITH (ALLOW_CONNECTIONS ...)
        node_bin = shutil.which('node')
        self.assertTrue(node_bin, 'node executable required for bootstrap contract test')
        with TemporaryDirectory() as td:
            app_db, _, _, _, run_env = self._setup_real_node_bootstrap_env(td, {'dbs': {'postgres': {
                'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {},
            }}})
            bad = subprocess.run(
                [node_bin, '-e',
                 'const {Client} = require("pg");'
                 '(async () => { const c = new Client({connectionString: "postgres://init:x@h/postgres"});'
                 'await c.connect(); await c.query(\'CREATE DATABASE "web" WITH (ALLOW_CONNECTIONS false)\'); })()'
                 '.catch((e) => { console.error(e.message); process.exit(1); });'],
                cwd=str(app_db), env=run_env, text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn('UNHANDLED_SQL', bad.stderr)
            good = subprocess.run(
                [node_bin, '-e',
                 'const {Client} = require("pg");'
                 '(async () => { const c = new Client({connectionString: "postgres://init:x@h/postgres"});'
                 'await c.connect(); await c.query(\'CREATE DATABASE "web" WITH ALLOW_CONNECTIONS false\');'
                 'const r = await c.query("SELECT 1 FROM pg_database WHERE datname = \'web\'");'
                 'console.log(r.rowCount); })()'
                 '.catch((e) => { console.error(e.message); process.exit(1); });'],
                cwd=str(app_db), env=run_env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(good.returncode, 0, good.stderr)
            self.assertEqual(good.stdout.strip(), '1')

    def test_dl85_retry_after_bootstrap_blocks_app_owned_relation(self):
        # Codex R21 P1: retry with persisted expectAbsent=true command after bootstrap revalidates
        # relation owners against cfg.managedRoles before drizzle-kit migrate (valid retry passes;
        # app-owned public.dl85_marker refuses WEBSITE_DB_UNEXPECTED_STATE with 0 new migrations).
        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo',
            'database.mode': 'external',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {
            'services': {
                'postgres': {'image': 'postgres:18'},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'mega2:1'},
                'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]},
                'megaui-collab': {'image': 'collab:1'},
                'megaui-next': {'image': 'megaui:1'},
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
        }
        plan_obj = sm.external_plan(vals, 'megaui')
        env_map = sm.external_env(plan_obj, {})
        with TemporaryDirectory() as td:
            root = Path(td) / 'root'
            root.mkdir()
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(
                td, {
                    'connLimits': {'init': 1, 'web_mig': 1, 'web_app': 1},
                    'dbs': {'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}}},
                }
            )
            rendered = sm.render(root, model, env_map, vals, verified={'absent_dbs': ['web']})
            cmd = rendered['services']['website-db-init']['command']
            run_cmd = list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))]

            # Run 1: initial bootstrap succeeds and runs drizzle-kit migrate once.
            r1 = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

            # Valid retry (non-managed relation owner e.g. web_mig, or empty) still succeeds.
            st_valid = json.loads(state_file.read_text(encoding='utf-8'))
            st_valid['dbs']['web']['relations'] = [{'schema': 'public', 'name': 'drizzle_migrations', 'owner': 'web_mig'}]
            state_file.write_text(json.dumps(st_valid), encoding='utf-8')
            r2 = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(
                pnpm_log.read_text(encoding='utf-8').splitlines(),
                ['exec drizzle-kit migrate', 'exec drizzle-kit migrate'],
            )

            # Retry after web_app creates public.dl85_marker(id integer) refuses before migration (0 new pnpm calls).
            st_bad = json.loads(state_file.read_text(encoding='utf-8'))
            st_bad['dbs']['web']['relations'].append({'schema': 'public', 'name': 'dl85_marker', 'owner': 'web_app'})
            state_file.write_text(json.dumps(st_bad), encoding='utf-8')
            r3 = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(r3.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', r3.stderr)
            self.assertEqual(
                pnpm_log.read_text(encoding='utf-8').splitlines(),
                ['exec drizzle-kit migrate', 'exec drizzle-kit migrate'],
            )

            # Codex R22 P1: retry with public.dl85_marker owned by superuser 'postgres' OR unverified role 'reader'
            # also refuses WEBSITE_DB_UNEXPECTED_STATE with 0 new migrations.
            for bad_owner in ('postgres', 'reader'):
                with self.subTest(retry_unverified_owner=bad_owner):
                    st_sup = json.loads(state_file.read_text(encoding='utf-8'))
                    st_sup['dbs']['web']['relations'] = [
                        {'schema': 'public', 'name': 'drizzle_migrations', 'owner': 'web_mig'},
                        {'schema': 'public', 'name': 'dl85_marker', 'owner': bad_owner},
                    ]
                    state_file.write_text(json.dumps(st_sup), encoding='utf-8')
                    r_bad = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
                    self.assertNotEqual(r_bad.returncode, 0)
                    self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', r_bad.stderr)
                    self.assertEqual(
                        pnpm_log.read_text(encoding='utf-8').splitlines(),
                        ['exec drizzle-kit migrate', 'exec drizzle-kit migrate'],
                    )

        # Codex R22 P1 (existing target): verified inferred owner passes while new unverified owner refuses (0 pnpm calls)
        with TemporaryDirectory() as td_ex:
            root = Path(td_ex) / 'root'
            root.mkdir()
            pg_ex = {
                'nologinRoles': ['webowner'],
                'usageMemberships': [['web_mig', 'webowner']],
                'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {
                    'owner': 'control',
                    'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                            'migrate=c/control', 'web_mig=c/control', 'web_app=c/control', 'webowner=c/control'],
                    'dbCreate': ['web_mig'],
                    'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                    'web_mig': {'usage': True, 'create': True}},
                    'defaultAcl': [
                        {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                        {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
                        {'by': 'webowner', 'forRole': 'webowner', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                        {'by': 'webowner', 'forRole': 'webowner', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
                    ],
                    'relations': [{'schema': 'public', 'name': 'legacy_tbl', 'owner': 'webowner'}],
                },
            }}
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td_ex, pg_ex)
            rend_ex = sm.render(
                root, model, env_map, vals,
                verified={
                    'absent_dbs': [],
                    'website_db_oid': 16400,
                    'website_controls': ['control', 'init', 'migrate', 'reader', 'web_mig', 'webowner'],
                    'website_allowed_connect': ['app', 'control', 'init', 'migrate', 'reader', 'web_app', 'web_mig', 'webowner'],
                    'website_inferred_owners': ['webowner'],
                },
            )
            cmd_ex = rend_ex['services']['website-db-init']['command']
            run_ex = list(cmd_ex[:-1]) + [cmd_ex[-1].replace('/app/packages/database', str(app_db))]
            ok_ex = subprocess.run(run_ex, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(ok_ex.returncode, 0, ok_ex.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

            # Codex R23 P2-1: losing effective USAGE inheritance from web_mig -> webowner (leaving SET ROLE only)
            # refuses WEBSITE_DB_UNEXPECTED_STATE with 0 new migrations.
            st_no_inh = json.loads(state_file.read_text(encoding='utf-8'))
            st_no_inh['usageMemberships'] = []
            st_no_inh['setMemberships'] = [['web_mig', 'webowner']]
            state_file.write_text(json.dumps(st_no_inh), encoding='utf-8')
            bad_inh = subprocess.run(run_ex, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(bad_inh.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', bad_inh.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

            # Restore effective USAGE, then promote web_app (holding 0 relations) to rolsuper=true -> fails closed.
            st_ex_sup = json.loads(state_file.read_text(encoding='utf-8'))
            st_ex_sup['usageMemberships'] = [['web_mig', 'webowner']]
            st_ex_sup['superRoles'] = ['postgres', 'web_app']
            state_file.write_text(json.dumps(st_ex_sup), encoding='utf-8')
            bad_sup_ex = subprocess.run(run_ex, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(bad_sup_ex.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', bad_sup_ex.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

            st_ex_bad = json.loads(state_file.read_text(encoding='utf-8'))
            st_ex_bad['superRoles'] = ['postgres']
            st_ex_bad['dbs']['web']['relations'].append({'schema': 'public', 'name': 'new_rogue', 'owner': 'new_owner'})
            state_file.write_text(json.dumps(st_ex_bad), encoding='utf-8')
            bad_ex = subprocess.run(run_ex, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(bad_ex.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', bad_ex.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

        # Codex R23 P1-1: web_app promoted to superuser (or missing) with 0 relations fails closed BEFORE
        # any CREATE DATABASE, GRANT, or Drizzle migration on BOTH first-run bootstrap AND persisted retry.
        for mode_label, pg_init in (
            ('first_run_web_app_super', {'superRoles': ['postgres', 'web_app'], 'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
            }}),
            ('first_run_web_app_missing', {'missingRoles': ['web_app'], 'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
            }}),
            ('persisted_retry_web_app_super', {'superRoles': ['postgres', 'web_app'], 'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {
                    'owner': 'control',
                    'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                            'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                    'dbCreate': ['web_mig'],
                    'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                    'web_mig': {'usage': True, 'create': True}},
                    'defaultAcl': [
                        {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                        {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
                        {'by': 'control', 'forRole': 'control', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                        {'by': 'control', 'forRole': 'control', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
                    ],
                    'relations': [{'schema': 'public', 'name': 'drizzle_migrations', 'owner': 'web_mig'}],
                },
            }}),
        ):
            with self.subTest(managed_role_gate=mode_label), TemporaryDirectory() as td_mr:
                root = Path(td_mr) / 'root'
                root.mkdir()
                app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td_mr, pg_init)
                rend_mr = sm.render(root, model, env_map, vals, verified={'absent_dbs': ['web']})
                cmd_mr = rend_mr['services']['website-db-init']['command']
                run_mr = list(cmd_mr[:-1]) + [cmd_mr[-1].replace('/app/packages/database', str(app_db))]
                proc_mr = subprocess.run(run_mr, env=run_env, text=True, capture_output=True, check=False)
                self.assertNotEqual(proc_mr.returncode, 0)
                self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc_mr.stderr)
                self.assertFalse(pnpm_log.exists())
                sqls = [json.loads(ln)[2] for ln in sql_log.read_text(encoding='utf-8').splitlines()]
                self.assertFalse(any(s.startswith(('CREATE DATABASE', 'ALTER DATABASE', 'REVOKE ', 'GRANT ', 'ALTER DEFAULT PRIVILEGES')) for s in sqls), sqls)

        # Codex R54 P1: control/init/migration roles (init, control, web_mig) promoted to superuser
        # or missing must also fail closed BEFORE any DDL/write SQL or drizzle-kit migrate on both
        # first_run (absent_dbs=['web']) and zero-relation restart (both absent_dbs=['web'] retry
        # and absent_dbs=[] steady-state restart).
        zero_rel_web = {
            'oid': 16400,
            'comment': 'mega2:website-db-init:demo:web',
            'owner': 'control',
            'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                    'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
            'dbCreate': ['web_mig'],
            'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                            'web_mig': {'usage': True, 'create': True}},
            'defaultAcl': [
                {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
                {'by': 'control', 'forRole': 'control', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                {'by': 'control', 'forRole': 'control', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
            ],
            'relations': [],
        }
        for ctl_role in ('init', 'control', 'web_mig'):
            for mode_label, verified_arg, pg_init in (
                (f'first_run_{ctl_role}_super', {'absent_dbs': ['web']}, {
                    'superRoles': ['postgres', ctl_role],
                    'dbs': {'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}}},
                }),
                (f'first_run_{ctl_role}_missing', {'absent_dbs': ['web']}, {
                    'missingRoles': [ctl_role],
                    'dbs': {'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}}},
                }),
                (f'zero_rel_retry_{ctl_role}_super', {'absent_dbs': ['web']}, {
                    'superRoles': ['postgres', ctl_role],
                    'dbs': {
                        'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                        'web': copy.deepcopy(zero_rel_web),
                    },
                }),
                (f'zero_rel_existing_{ctl_role}_super', {'absent_dbs': [], 'website_db_oid': 16400}, {
                    'superRoles': ['postgres', ctl_role],
                    'dbs': {
                        'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                        'web': copy.deepcopy(zero_rel_web),
                    },
                }),
            ):
                with self.subTest(control_role_gate=mode_label), TemporaryDirectory() as td_ctl:
                    root = Path(td_ctl) / 'root'
                    root.mkdir()
                    app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td_ctl, pg_init)
                    rend_ctl = sm.render(root, model, env_map, vals, verified=verified_arg)
                    cmd_ctl = rend_ctl['services']['website-db-init']['command']
                    run_ctl = list(cmd_ctl[:-1]) + [cmd_ctl[-1].replace('/app/packages/database', str(app_db))]
                    proc_ctl = subprocess.run(run_ctl, env=run_env, text=True, capture_output=True, check=False)
                    self.assertNotEqual(proc_ctl.returncode, 0)
                    self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc_ctl.stderr)
                    self.assertFalse(pnpm_log.exists())
                    sqls = [json.loads(ln)[2] for ln in sql_log.read_text(encoding='utf-8').splitlines()]
                    self.assertFalse(any(s.startswith(('CREATE DATABASE', 'ALTER DATABASE', 'REVOKE ', 'GRANT ', 'ALTER DEFAULT PRIVILEGES')) for s in sqls), sqls)

    def test_dl85_schema_owner_change_between_samples_refused(self):
        # Codex R24 P1: storage-only ALTER SCHEMA public OWNER TO control between Sample 1 and Sample 2
        # (with nspacl=None, table owners, memberships, DB ACLs/dependencies, and default ACLs unchanged)
        # triggers EXTERNAL_PG_CATALOG_CHANGED, and preimage records nspowner.
        def _make_cat():
            cat = Catalog()
            cat.dbs['main']['dependencies'] = ['app', 'control']
            cat.acls['main'] = [
                {'schema': 'public', 'nspowner': _BASE_OIDS['app'], 'nspacl': None,
                 'relname': 'repo_app', 'relacl': None, 'owner': 'app'},
                {'schema': 'public', 'nspowner': _BASE_OIDS['app'], 'nspacl': None,
                 'relname': 'repo_ctl', 'relacl': None, 'owner': 'control'},
            ]
            return cat

        cat_ok = _make_cat()
        res_ok = sm.role_precheck(self.plan, cat_ok)
        self.assertEqual(res_ok['external_pg_lock_state']['orig_schema_table_acl']['main'][0]['nspowner'],
                         _BASE_OIDS['app'])

        cat_drift = _make_cat()
        acl_calls = {'n': 0}

        def flip_schema_owner(c, dsn, db, sql):
            acl_calls['n'] += 1
            if acl_calls['n'] == 2:
                for row in c.acls['main']:
                    row['nspowner'] = _BASE_OIDS['control']

        cat_drift.hooks['ACL'] = flip_schema_owner
        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_CATALOG_CHANGED$'):
            sm.role_precheck(self.plan, cat_drift)
        self.assertEqual(acl_calls['n'], 2)

    def test_dl85_quoted_acl_hyphenated_role_name(self):
        # Claude R24 N1: quoted PostgreSQL ACL entries (e.g. hyphenated role "web-app") parse accurately
        # in _acl_entry_privs and pass full role_precheck default-privilege verification.
        self.assertEqual(
            sm._acl_entry_privs(['"web-app"=arwd/migrate', '"role""q"=rU/migrate']),
            {'web-app': {'a', 'r', 'w', 'd'}, 'role"q': {'r', 'U'}},
        )
        p_hyph = plan()
        p_hyph['roles']['migrator'] = 'migrate'
        p_hyph['business']['megaui'] = ('web-app', 'web')
        p_hyph['urls']['megaui'] = 'postgres://web-app:test@pg.invalid/web'
        p_hyph['urls']['migrator'] = 'postgres://migrate:test@pg.invalid/web'
        p_hyph['managed_dbs'] = ['main', 'web']
        c_hyph = Catalog()
        c_hyph.roles['web-app'] = dict(c_hyph.roles['app'], role='web-app', oid=16399)
        c_hyph.members.append(dict(member='control', parent='web-app', admin=True, inherit=False, set_option=False))
        c_hyph.dbs['web'] = dict(c_hyph.dbs['main'], db='web',
                                 direct=['control', 'reader', 'migrate', 'web-app'])
        c_hyph.acls['web'] = [{'schema': 'public', 'nspowner': 16385,
                               'nspacl': ['"web-app"=UC/control'],
                               'relname': None, 'relacl': None, 'owner': None}]
        c_hyph.default_acls['web'] = [
            {'role': 'migrate', 'schema': 'public', 'objtype': 'r', 'acl': ['"web-app"=arwd/migrate']},
            {'role': 'migrate', 'schema': 'public', 'objtype': 'S', 'acl': ['"web-app"=rU/migrate']},
        ]
        res = sm.role_precheck(p_hyph, c_hyph)
        self.assertEqual(res['managed_roles'], ['app', 'web-app'])

    def test_dl85_replaced_website_db_oid_and_unrelated_absent_creation_refused(self):
        # Codex R25 P2-5:
        # 1) Existing target replaced between preflight/render and startup with a same-name DB of a different d.oid
        #    (even with identical owner, CONNECT, schema, default grants, and 0 relations) refuses WEBSITE_DB_UNEXPECTED_STATE
        #    with 0 migrations.
        # 2) Absent target created concurrently by an unrelated process without our bootstrapTag refuses
        #    WEBSITE_DB_UNEXPECTED_STATE with 0 migrations, while genuine bootstrap + repeat startup succeeds.
        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo',
            'database.mode': 'external',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}

        cat = Catalog()
        cat.roles['web_app'] = dict(cat.roles['app'], role='web_app', oid=16395)
        cat.roles['web_mig'] = dict(cat.roles['migrate'], role='web_mig', oid=16396)
        cat.roles['init'] = dict(cat.roles['reader'], role='init', oid=16397, create_db=True)
        cat.members.extend([
            dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False),
            dict(member='init', parent='control', admin=False, inherit=False, set_option=True),
        ])
        cat.dbs['main']['direct'] = ['control', 'reader', 'migrate', 'init', 'web_mig', 'app']
        cat.dbs['web'] = dict(cat.dbs['main'], db='web', db_oid=16400,
                              direct=['control', 'reader', 'migrate', 'init', 'web_mig', 'web_app'])
        cat.acls['web'] = [{'schema': 'public', 'nspowner': 16385,
                            'nspacl': ['web_app=UC/control', 'web_mig=UC/control'],
                            'relname': None, 'relacl': None, 'owner': None}]
        cat.default_acls['web'] = [
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/web_mig']},
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'S', 'acl': ['web_app=rU/web_mig']},
        ]
        with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                [{'current_database': db}] if sql == 'SELECT current_database()' else cat(dsn, db, sql, params))):
            verified_ex = sm.verify_external(vals)
        self.assertEqual(verified_ex['website_db_oid'], 16400)
        env_ex = sm.external_env(verified_ex, {})

        with TemporaryDirectory() as td_ex:
            root = Path(td_ex) / 'root'
            root.mkdir()
            pg_ex = {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {
                    'oid': 16400,
                    'owner': 'control',
                    'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                            'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                    'dbCreate': ['web_mig'],
                    'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                    'web_mig': {'usage': True, 'create': True}},
                    'defaultAcl': [
                        {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                        {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
                    ],
                },
            }}
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td_ex, pg_ex)
            rend_ex = sm.render(root, model, env_ex, vals, verified=verified_ex)
            cmd_ex = rend_ex['services']['website-db-init']['command']
            run_ex = list(cmd_ex[:-1]) + [cmd_ex[-1].replace('/app/packages/database', str(app_db))]

            # Matching OID 16400 passes once.
            ok_ex = subprocess.run(run_ex, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(ok_ex.returncode, 0, ok_ex.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

            # Same-name replacement DB with different OID (16999), identical ACLs/grants, 0 relations -> fails closed!
            st_swapped = json.loads(state_file.read_text(encoding='utf-8'))
            st_swapped['dbs']['web']['oid'] = 16999
            state_file.write_text(json.dumps(st_swapped), encoding='utf-8')
            bad_swap = subprocess.run(run_ex, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(bad_swap.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', bad_swap.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

        # 2) Absent target created concurrently by an unrelated process (no bootstrapTag comment) fails closed,
        #    while genuine bootstrap (rowCount=0) sets COMMENT ON DATABASE and repeat startup passes.
        boot_defaults = [
            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
            {'by': 'control', 'forRole': 'control', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
            {'by': 'control', 'forRole': 'control', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
        ]
        with TemporaryDirectory() as td_unrel:
            root = Path(td_unrel) / 'root'
            root.mkdir()
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td_unrel, {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                'web': {
                    'oid': 16999,
                    'comment': None,
                    'owner': 'control',
                    'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                            'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                    'dbCreate': ['web_mig'],
                    'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                    'web_mig': {'usage': True, 'create': True}},
                    'defaultAcl': boot_defaults,
                },
            }})
            rend_abs = sm.render(root, model, env_ex, vals, verified={'absent_dbs': ['web']})
            cmd_abs = rend_abs['services']['website-db-init']['command']
            run_abs = list(cmd_abs[:-1]) + [cmd_abs[-1].replace('/app/packages/database', str(app_db))]
            proc_unrel = subprocess.run(run_abs, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(proc_unrel.returncode, 0)
            self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc_unrel.stderr)
            self.assertFalse(pnpm_log.exists())

        with TemporaryDirectory() as td_boot:
            root = Path(td_boot) / 'root'
            root.mkdir()
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td_boot, {'dbs': {
                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
            }})
            rend_boot = sm.render(root, model, env_ex, vals, verified={'absent_dbs': ['web']})
            cmd_boot = rend_boot['services']['website-db-init']['command']
            run_boot = list(cmd_boot[:-1]) + [cmd_boot[-1].replace('/app/packages/database', str(app_db))]
            r_boot = subprocess.run(run_boot, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(r_boot.returncode, 0, r_boot.stderr)
            r_repeat = subprocess.run(run_boot, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(r_repeat.returncode, 0, r_repeat.stderr)
            self.assertEqual(
                pnpm_log.read_text(encoding='utf-8').splitlines(),
                ['exec drizzle-kit migrate', 'exec drizzle-kit migrate'],
            )

    def test_dl85_r27_single_connection_init_migrator_and_zero_capacity_refusal(self):
        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo',
            'database.mode': 'external',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
        })
        cat = Catalog()
        cat.roles['web_app'] = dict(cat.roles['app'], role='web_app', oid=16395, connlimit=1)
        cat.roles['web_mig'] = dict(cat.roles['migrate'], role='web_mig', oid=16396, connlimit=1)
        cat.roles['init'] = dict(cat.roles['reader'], role='init', oid=16397, create_db=True, connlimit=1)
        cat.members.extend([
            dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False),
            dict(member='init', parent='control', admin=False, inherit=False, set_option=True),
        ])
        cat.dbs['main']['direct'] = ['control', 'reader', 'migrate', 'init', 'web_mig', 'app']

        # 1) verify_external refuses connlimit=0 on unprobed web_mig/init/web_app when web is absent.
        for zero_role in ('web_mig', 'init', 'web_app'):
            cat_zero = copy.deepcopy(cat)
            cat_zero.roles[zero_role]['connlimit'] = 0
            def read_absent(dsn, db, sql, params=(), _c=cat_zero):
                if sql == 'SELECT current_database()':
                    if db == 'web':
                        raise sm.Refusal('PROBE_FAILED')
                    return [{'current_database': db}]
                if 'pg_database WHERE datname = ANY' in sql:
                    return []
                return _c(dsn, db, sql, params)
            with self.subTest(verify_external_zero_role=zero_role):
                with patch.object(sm, 'pg_read', side_effect=read_absent):
                    with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_MIGRATOR_CONNLIMIT_LOW'):
                        sm.verify_external(vals)

        # 2) Both Linux & macOS Compose templates complete absent bootstrap AND repeat startup with connlimit=1.
        def read_abs_ok(dsn, db, sql, params=()):
            if sql == 'SELECT current_database()':
                if db == 'web':
                    raise sm.Refusal('PROBE_FAILED')
                return [{'current_database': db}]
            if 'pg_database WHERE datname = ANY' in sql:
                return []
            return cat(dsn, db, sql, params)
        with patch.object(sm, 'pg_read', side_effect=read_abs_ok):
            verified_abs = sm.verify_external(vals)
        env_abs = sm.external_env(verified_abs, {})

        for tpl_name in ('linux-megaui-compose.yml', 'macos-orbstack-megaui-compose.yml'):
            compose_lines = (STAGE / tpl_name).read_text(encoding='utf-8').splitlines()
            start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
            end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
            full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
            model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}
            with self.subTest(template=tpl_name), TemporaryDirectory() as td:
                root = Path(td) / 'root'
                root.mkdir()
                app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td, {
                    'connLimits': {'init': 1, 'web_mig': 1, 'web_app': 1},
                    'dbs': {'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}}},
                })
                rend = sm.render(root, model, env_abs, vals, verified=verified_abs)
                cmd = rend['services']['website-db-init']['command']
                self.assertIn('if (!adminEnded) await admin.end();', cmd[-1])
                run_cmd = list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))]
                p1 = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
                self.assertEqual(p1.returncode, 0, p1.stderr)
                p2 = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
                self.assertEqual(p2.returncode, 0, p2.stderr)
                self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(),
                                 ['exec drizzle-kit migrate', 'exec drizzle-kit migrate'])
                st_done = json.loads(state_file.read_text(encoding='utf-8'))
                self.assertEqual(st_done['peakByUser'].get('init'), 1)
                self.assertEqual(st_done['peakByUser'].get('web_mig'), 1)
                self.assertTrue(all(v == 0 for v in st_done['activeByUser'].values()))

        # 3) Pre-existing target restart with connlimit=1 for init + web_mig passes cleanly with peak=1.
        cat_ex = copy.deepcopy(cat)
        cat_ex.dbs['web'] = dict(cat_ex.dbs['main'], db='web', db_oid=16400,
                                 direct=['control', 'reader', 'migrate', 'init', 'web_mig', 'web_app'])
        cat_ex.acls['web'] = [{'schema': 'public', 'nspowner': 16385,
                               'nspacl': ['web_app=UC/control', 'web_mig=UC/control'],
                               'relname': None, 'relacl': None, 'owner': None}]
        cat_ex.default_acls['web'] = [
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'r', 'acl': ['web_app=arwd/web_mig']},
            {'role': 'web_mig', 'schema': 'public', 'objtype': 'S', 'acl': ['web_app=rU/web_mig']},
        ]
        with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                [{'current_database': db}] if sql == 'SELECT current_database()' else cat_ex(dsn, db, sql, params))):
            verified_ex = sm.verify_external(vals)
        env_ex = sm.external_env(verified_ex, {})
        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}
        with TemporaryDirectory() as td_ex:
            root = Path(td_ex) / 'root'
            root.mkdir()
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td_ex, {
                'connLimits': {'init': 1, 'web_mig': 1, 'web_app': 1},
                'dbs': {
                    'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                    'web': {
                        'oid': 16400,
                        'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True}},
                        'defaultAcl': [
                            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'SELECT, INSERT, UPDATE, DELETE', 'kind': 'TABLES', 'to': 'web_app'},
                            {'by': 'web_mig', 'forRole': 'web_mig', 'privs': 'USAGE, SELECT', 'kind': 'SEQUENCES', 'to': 'web_app'},
                        ],
                    },
                },
            })
            rend_ex = sm.render(root, model, env_ex, vals, verified=verified_ex)
            cmd_ex = rend_ex['services']['website-db-init']['command']
            run_ex = list(cmd_ex[:-1]) + [cmd_ex[-1].replace('/app/packages/database', str(app_db))]
            pe1 = subprocess.run(run_ex, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(pe1.returncode, 0, pe1.stderr)
            pe2 = subprocess.run(run_ex, env=run_env, text=True, capture_output=True, check=False)
            self.assertEqual(pe2.returncode, 0, pe2.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(),
                             ['exec drizzle-kit migrate', 'exec drizzle-kit migrate'])
            st_ex = json.loads(state_file.read_text(encoding='utf-8'))
            self.assertEqual(st_ex['peakByUser'].get('init'), 1)
            self.assertTrue(all(v == 0 for v in st_ex['activeByUser'].values()))

            # Early-exit path (unexpected missing DB under expectAbsent=False) closes admin cleanly with connlimit=1.
            st_ex['dbs'].pop('web')
            state_file.write_text(json.dumps(st_ex), encoding='utf-8')
            pe_miss = subprocess.run(run_ex, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(pe_miss.returncode, 0)
            self.assertIn('WEBSITE_DB_MISSING_AFTER_PRECHECK', pe_miss.stderr)
            st_miss = json.loads(state_file.read_text(encoding='utf-8'))
            self.assertTrue(all(v == 0 for v in st_miss['activeByUser'].values()))

            # Pre-occupied single connection proves Client tracker rejects > 1 concurrent session.
            st_miss['activeByUser'] = {'init': 1}
            state_file.write_text(json.dumps(st_miss), encoding='utf-8')
            pe_busy = subprocess.run(run_ex, env=run_env, text=True, capture_output=True, check=False)
            self.assertNotEqual(pe_busy.returncode, 0)
            self.assertIn('TOO_MANY_CONNECTIONS_FOR_ROLE:init', pe_busy.stderr)

    def test_dl85_datconnlimit_drift_and_validation(self):
        # Codex R55 P2-1: datconnlimit must be validated, captured in orig_connlimit, and stable across reads
        for bad_limit in (None, '7', True, 7.5):
            with self.subTest(bad_datconnlimit=bad_limit):
                c_bad = Catalog()
                c_bad.dbs['main']['datconnlimit'] = bad_limit
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_UNREADABLE'):
                    sm.role_precheck(self.plan, c_bad)

        c_drift = Catalog()
        c_drift.dbs['main']['datconnlimit'] = 7
        db_reads = [0]
        def mutate_limit(cat, dsn, db, sql):
            db_reads[0] += 1
            if db_reads[0] == 2:
                cat.dbs['main']['datconnlimit'] = 9
        c_drift.hooks['DB'] = mutate_limit
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_CATALOG_CHANGED'):
            sm.role_precheck(self.plan, c_drift)

    def test_dl85_owner_classification_login_nologin_and_alias(self):
        # Codex R55 P1-1: distinct LOGIN explicit/inferred owners join managed_roles (fenced by REVOKE,
        # require ADMIN OPTION + NOINHERIT, and undergo B isolation in both samples); NOLOGIN and
        # control-aliased owners remain in control_and_migrator_roles.
        for use_explicit in (True, False):
            with self.subTest(mode='distinct_login', use_explicit=use_explicit):
                p = plan()
                p['managed_dbs'] = ['alpha', 'main']
                p['roles']['migrator'] = 'migrate'
                p['urls']['migrator'] = 'postgres://migrate:test@pg.invalid/main'
                p['business']['megaui'] = ('app', 'main')
                p['urls']['megaui'] = p['urls']['mega2']
                if use_explicit:
                    p['owner'] = 'webowner'

                def make_login_cat():
                    c = Catalog()
                    c.dbs['alpha'] = dict(c.dbs['main'], db='alpha', direct=['control', 'reader', 'migrate', 'app'])
                    c.roles['webowner'] = dict(c.roles['app'], role='webowner', login=True, connlimit=2)
                    c.members.extend([
                        dict(member='control', parent='webowner', admin=True, inherit=False, set_option=False),
                        dict(member='migrate', parent='webowner', admin=False, inherit=True, set_option=False),
                    ])
                    c.acls['alpha'] = [{'schema': 'public', 'nspacl': ['app=UC/control'], 'relname': None, 'relacl': None, 'owner': None}]
                    c.acls['main'] = [{'schema': 'public', 'nspacl': None, 'relname': 'repo', 'relacl': ['app=rw/webowner'], 'owner': 'webowner'}]
                    c.default_acls['main'] = [
                        {'role': r, 'schema': 'public', 'objtype': objt, 'acl': [f'app={bits}/{r}']}
                        for r in ('migrate', 'webowner') for objt, bits in (('r', 'arwd'), ('S', 'rU'))
                    ]
                    return c

                res = sm.role_precheck(p, make_login_cat())
                self.assertEqual(res['managed_roles'], ['app', 'webowner'])
                self.assertNotIn('webowner', res['control_and_migrator_roles'])
                self.assertEqual(res['statements'], [
                    'REVOKE CONNECT ON DATABASE "alpha" FROM PUBLIC, "app", "webowner"',
                    'REVOKE CONNECT ON DATABASE "main" FROM PUBLIC, "app", "webowner"',
                ])

                # Distinct LOGIN owner without ADMIN OPTION on admin is refused
                c_no_adm = make_login_cat()
                c_no_adm.members = [m for m in c_no_adm.members if not (m['member'] == 'control' and m['parent'] == 'webowner')]
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_ADMIN_OPTION_REQUIRED'):
                    sm.role_precheck(p, c_no_adm)

                # Distinct LOGIN owner without migrator USAGE is refused
                c_no_mig = make_login_cat()
                c_no_mig.members = [m for m in c_no_mig.members if not (m['member'] == 'migrate' and m['parent'] == 'webowner')]
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_OWNER_UNREACHABLE'):
                    sm.role_precheck(p, c_no_mig)

                # Distinct LOGIN owner with a B session in sample 1 or sample 2 refuses EXTERNAL_PG_SHARED_ROLE
                c_b1 = make_login_cat()
                c_b1.dbs['B']['active'] = ['webowner']
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
                    sm.role_precheck(p, c_b1)

                c_b2 = make_login_cat()
                b2_reads = [0]
                def inject_b2(cat, dsn, db, sql, _reads=b2_reads):
                    _reads[0] += 1
                    if _reads[0] == 2:
                        cat.dbs['B']['active'] = ['webowner']
                c_b2.hooks['DB'] = inject_b2
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
                    sm.role_precheck(p, c_b2)

        # Control-aliased owner (explicit & inferred) remains in control_and_migrator_roles and requires LOGIN
        for use_explicit in (True, False):
            with self.subTest(mode='control_alias', use_explicit=use_explicit):
                p_al = plan()
                p_al['roles']['migrator'] = 'migrate'
                p_al['urls']['migrator'] = 'postgres://migrate:test@pg.invalid/main'
                p_al['business']['megaui'] = ('web_app', 'main')
                p_al['urls']['megaui'] = 'postgres://web_app:test@pg.invalid/main'
                if use_explicit:
                    p_al['owner'] = 'migrate'
                c_al = Catalog()
                c_al.roles['web_app'] = dict(c_al.roles['app'], role='web_app')
                c_al.members.append(dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False))
                c_al.dbs['main']['direct'].append('web_app')
                c_al.acls['main'] = [{'schema': 'public', 'nspacl': None, 'relname': 'repo',
                                       'relacl': None, 'owner': 'migrate'}]
                c_al.default_acls['main'] = [
                    {'role': 'migrate', 'schema': 'public', 'objtype': objt, 'acl': [f'web_app={bits}/migrate']}
                    for objt, bits in (('r', 'arwd'), ('S', 'rU'))
                ]
                res_al = sm.role_precheck(p_al, c_al)
                self.assertEqual(res_al['managed_roles'], ['app', 'web_app'])
                self.assertIn('migrate', res_al['control_and_migrator_roles'])

        # End-to-end verify_external + render + real node website-db-init with distinct LOGIN explicit owner
        vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo85',
            'database.mode': 'external',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
            'database.external_object_owner_role': 'webowner',
        })
        cat_e2e = Catalog()
        cat_e2e.roles['web_app'] = dict(cat_e2e.roles['app'], role='web_app')
        cat_e2e.roles['web_mig'] = dict(cat_e2e.roles['migrate'], role='web_mig')
        cat_e2e.roles['init'] = dict(cat_e2e.roles['reader'], role='init', create_db=True)
        cat_e2e.roles['webowner'] = dict(cat_e2e.roles['app'], role='webowner', login=True)
        cat_e2e.members.extend([
            dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False),
            dict(member='control', parent='webowner', admin=True, inherit=False, set_option=False),
            dict(member='web_mig', parent='webowner', admin=False, inherit=True, set_option=False),
        ])
        direct_e2e = ['control', 'reader', 'migrate', 'init', 'web_mig', 'web_app', 'webowner']
        cat_e2e.dbs['main']['direct'] = list(direct_e2e) + ['app']
        cat_e2e.dbs['web'] = dict(cat_e2e.dbs['main'], db='web', direct=list(direct_e2e))
        cat_e2e.acls['web'] = [{
            'schema': 'public',
            'nspacl': ['web_app=UC/control', 'web_mig=UC/control', 'webowner=UC/control'],
            'relname': 'legacy_tbl',
            'relacl': ['web_app=rw/webowner'],
            'owner': 'webowner',
        }]
        cat_e2e.default_acls['web'] = [
            {'role': r, 'schema': 'public', 'objtype': objt, 'acl': [f'web_app={bits}/{r}']}
            for r in ('web_mig', 'webowner') for objt, bits in (('r', 'arwd'), ('S', 'rU'))
        ]
        with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                [{'current_database': db}] if sql == 'SELECT current_database()' else cat_e2e(dsn, db, sql, params))):
            verified_e2e = sm.verify_external(vals)
        self.assertEqual(verified_e2e['website_managed_roles'], ['app', 'web_app', 'webowner'])
        self.assertNotIn('webowner', verified_e2e['website_controls'])

        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}
        env_w = sm.external_env(verified_e2e, {})

        with TemporaryDirectory() as td:
            root = Path(td) / 'root'
            root.mkdir()
            pg_st = {
                'usageMemberships': [['web_mig', 'webowner']],
                'dbs': {
                    'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                    'web': {
                        'owner': 'control',
                        'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                'migrate=c/control', 'web_mig=c/control', 'web_app=c/control', 'webowner=c/control'],
                        'dbCreate': ['web_mig'],
                        'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                        'web_mig': {'usage': True, 'create': True},
                                        'webowner': {'usage': True, 'create': True}},
                        'defaultAcl': [
                            {'by': r, 'forRole': r, 'privs': privs, 'kind': kind, 'to': 'web_app'}
                            for r in ('web_mig', 'webowner')
                            for kind, privs in (('TABLES', 'SELECT, INSERT, UPDATE, DELETE'), ('SEQUENCES', 'USAGE, SELECT'))
                        ],
                        'relations': [{'schema': 'public', 'name': 'legacy_tbl', 'owner': 'webowner'}],
                    },
                },
            }
            app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td, pg_st)
            rendered = sm.render(root, model, env_w, vals, verified=verified_e2e)
            cmd = rendered['services']['website-db-init']['command']
            proc_ok = subprocess.run(
                list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))],
                env=run_env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

    def test_dl85_persisted_wrapper_refuses_owner_login_drift_both_directions(self):
        # Codex R57 P1: persisted website-db-init must carry verified owner rolcanlogin flags and fail closed
        # before any DDL or migration when webowner drifts NOLOGIN -> LOGIN or LOGIN -> NOLOGIN
        # (for both existing-DB and missing-DB topologies).
        base_vals = dict(external_values(), **{
            'deployment.mode': 'megaui',
            'deployment.project_name': 'demo85',
            'database.mode': 'external',
            'database.external_prebuilt': False,
            'database.external_megaui_url': 'postgres://web_app:test@pg.invalid/web',
            'database.external_migrator_url': 'postgres://web_mig:test@pg.invalid/web',
            'database.external_db_init_admin_url': 'postgres://init:test@pg.invalid/postgres',
            'database.external_object_owner_role': 'webowner',
        })
        compose_lines = (STAGE / 'linux-megaui-compose.yml').read_text(encoding='utf-8').splitlines()
        start = next(i for i, ln in enumerate(compose_lines) if ln.strip() == 'node -e "')
        end = next(i for i in range(start + 1, len(compose_lines)) if compose_lines[i].strip() == '"')
        full_wrapper = '\n'.join(ln[8:] for ln in compose_lines[start:end + 2])
        model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', full_wrapper]}}}

        ddl_prefixes = ('CREATE ', 'ALTER ', 'GRANT ', 'REVOKE ', 'COMMENT ', 'SET ', 'RESET ')

        for start_login in (False, True):
            for db_missing in (False, True):
                with self.subTest(start_login=start_login, db_missing=db_missing):
                    cat = Catalog()
                    cat.roles['web_app'] = dict(cat.roles['app'], role='web_app')
                    cat.roles['web_mig'] = dict(cat.roles['migrate'], role='web_mig')
                    cat.roles['init'] = dict(cat.roles['reader'], role='init', create_db=True)
                    cat.roles['webowner'] = dict(cat.roles['app'], role='webowner', login=start_login)
                    cat.members.extend([
                        dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False),
                        dict(member='init', parent='control', admin=False, inherit=False, set_option=True),
                        dict(member='web_mig', parent='webowner', admin=False, inherit=True, set_option=False),
                    ])
                    if start_login:
                        cat.members.append(
                            dict(member='control', parent='webowner', admin=True, inherit=False, set_option=False)
                        )
                    direct_all = ['control', 'reader', 'migrate', 'init', 'web_mig', 'webowner']
                    cat.dbs['main']['direct'] = list(direct_all) + ['app']
                    if not db_missing:
                        cat.dbs['web'] = dict(cat.dbs['main'], db='web', db_oid=16400,
                                               direct=list(direct_all) + ['web_app'])
                        cat.acls['web'] = [{'schema': 'public',
                                            'nspacl': ['web_app=UC/control', 'web_mig=UC/control', 'webowner=UC/control'],
                                            'relname': 'repo', 'relacl': ['web_app=rw/webowner'], 'owner': 'webowner'}]
                        cat.default_acls['web'] = [
                            {'role': r, 'schema': 'public', 'objtype': objt, 'acl': [f'web_app={bits}/{r}']}
                            for r in ('web_mig', 'webowner') for objt, bits in (('r', 'arwd'), ('S', 'rU'))
                        ]

                    def read_fn(dsn, db, sql, params=(), _c=cat, _missing=db_missing):
                        if sql == 'SELECT current_database()':
                            if _missing and db == 'web':
                                raise sm.Refusal('PROBE_FAILED')
                            return [{'current_database': db}]
                        if _missing and 'pg_database WHERE datname = ANY' in sql:
                            return []
                        return _c(dsn, db, sql, params)

                    with patch.object(sm, 'pg_read', side_effect=read_fn):
                        verified = sm.verify_external(base_vals)

                    self.assertEqual(verified['website_owner_logins'], {'webowner': start_login})
                    if start_login:
                        self.assertIn('webowner', verified['website_managed_roles'])
                        self.assertNotIn('webowner', verified['website_controls'])
                    else:
                        self.assertIn('webowner', verified['website_controls'])
                        self.assertNotIn('webowner', verified['website_managed_roles'])

                    if not start_login and not db_missing:
                        # Codex reproduction: flipping only webowner.login false -> true causes fresh
                        # role_precheck to refuse EXTERNAL_PG_ADMIN_OPTION_REQUIRED.
                        cat_flipped = copy.deepcopy(cat)
                        cat_flipped.roles['webowner']['login'] = True
                        with patch.object(sm, 'pg_read', side_effect=lambda dsn, db, sql, params=(): (
                                [{'current_database': db}] if sql == 'SELECT current_database()'
                                else cat_flipped(dsn, db, sql, params))):
                            with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_ADMIN_OPTION_REQUIRED$'):
                                sm.verify_external(base_vals)

                    env_w = sm.external_env(verified, {})
                    with TemporaryDirectory() as td:
                        root = Path(td) / 'root'
                        root.mkdir()
                        rendered = sm.render(root, model, env_w, base_vals, verified=verified)
                        cmd = rendered['services']['website-db-init']['command']
                        b64 = cmd[-1].split("Buffer.from('", 1)[1].split("', 'base64')", 1)[0]
                        cfg = json.loads(base64.b64decode(b64).decode('utf-8'))
                        self.assertEqual(cfg['ownerLogins'], {'webowner': start_login})

                        pg_st = {
                            'nologinRoles': ['webowner'] if not start_login else [],
                            'usageMemberships': [['web_mig', 'webowner']],
                            'dbs': {
                                'postgres': {'owner': 'control', 'acl': None, 'dbCreate': [], 'schemaPrivs': {}},
                            },
                        }
                        if not db_missing:
                            pg_st['dbs']['web'] = {
                                'oid': 16400,
                                'owner': 'control',
                                'acl': ['control=CTc/control', 'init=c/control', 'reader=c/control',
                                        'migrate=c/control', 'web_mig=c/control', 'web_app=c/control', 'webowner=c/control'],
                                'dbCreate': ['web_mig'],
                                'schemaPrivs': {'web_app': {'usage': True, 'create': True},
                                                'web_mig': {'usage': True, 'create': True},
                                                'webowner': {'usage': True, 'create': True}},
                                'defaultAcl': [
                                    {'by': r, 'forRole': r, 'privs': privs, 'kind': kind, 'to': 'web_app'}
                                    for r in ('web_mig', 'webowner')
                                    for kind, privs in (('TABLES', 'SELECT, INSERT, UPDATE, DELETE'), ('SEQUENCES', 'USAGE, SELECT'))
                                ],
                                'relations': [{'schema': 'public', 'name': 'repo', 'owner': 'webowner'}],
                            }

                        # 1) Mutate ONLY webowner rolcanlogin in the opposite direction before running persisted wrapper.
                        pg_drifted = copy.deepcopy(pg_st)
                        pg_drifted['nologinRoles'] = [] if not start_login else ['webowner']
                        app_db, state_file, sql_log, pnpm_log, run_env = self._setup_real_node_bootstrap_env(td, pg_drifted)
                        run_cmd = list(cmd[:-1]) + [cmd[-1].replace('/app/packages/database', str(app_db))]
                        proc_bad = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
                        self.assertNotEqual(proc_bad.returncode, 0)
                        self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc_bad.stderr)
                        self.assertFalse(pnpm_log.exists(), 'drizzle-kit migrate must NOT run on rolcanlogin drift')
                        logged_sqls = [json.loads(ln)[2] for ln in sql_log.read_text(encoding='utf-8').splitlines()]
                        self.assertFalse(any(s.startswith(ddl_prefixes) for s in logged_sqls), logged_sqls)
                        if db_missing:
                            self.assertNotIn('web', json.loads(state_file.read_text(encoding='utf-8'))['dbs'])

                        # 2) Also verify configured login role losing rolcanlogin fails closed with zero DDL/migrations.
                        pg_cfg_nologin = copy.deepcopy(pg_st)
                        pg_cfg_nologin['nologinRoles'] = sorted(set(pg_cfg_nologin['nologinRoles']) | {'web_app'})
                        state_file.write_text(json.dumps(pg_cfg_nologin), encoding='utf-8')
                        sql_log.write_text('', encoding='utf-8')
                        proc_cfg = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
                        self.assertNotEqual(proc_cfg.returncode, 0)
                        self.assertIn('WEBSITE_DB_UNEXPECTED_STATE', proc_cfg.stderr)
                        self.assertFalse(pnpm_log.exists())
                        cfg_sqls = [json.loads(ln)[2] for ln in sql_log.read_text(encoding='utf-8').splitlines()]
                        self.assertFalse(any(s.startswith(ddl_prefixes) for s in cfg_sqls), cfg_sqls)

                        # 3) Matching rolcanlogin succeeds and executes drizzle-kit migrate.
                        state_file.write_text(json.dumps(pg_st), encoding='utf-8')
                        proc_ok = subprocess.run(run_cmd, env=run_env, text=True, capture_output=True, check=False)
                        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
                        self.assertEqual(pnpm_log.read_text(encoding='utf-8').splitlines(), ['exec drizzle-kit migrate'])

    def test_dl124_no_signal_backend(self):
        normalized = ' '.join(sm.ROLE_SQL.split())
        self.assertRegex(
            normalized,
            r">=\s*160000\s+THEN\s+pg_has_role\(oid, 'pg_signal_backend', 'USAGE'\)\s+"
            r"ELSE\s+pg_has_role\(oid, 'pg_signal_backend', 'MEMBER'\)")
        self.catalog.roles['control']['signal'] = False
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SIGNAL_BACKEND_REQUIRED'):
            sm.role_precheck(self.plan, self.catalog)

        # PG >= 16: MEMBER without USAGE (e.g. INHERIT FALSE or NOINHERIT) is refused; USAGE passes
        c_pg16_bad = Catalog()
        c_pg16_bad.server_version_num = 160004
        c_pg16_bad.roles['control'].update(signal_member=True, signal_usage=False)
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SIGNAL_BACKEND_REQUIRED'):
            sm.role_precheck(self.plan, c_pg16_bad)

        c_pg16_ok = Catalog()
        c_pg16_ok.server_version_num = 160004
        c_pg16_ok.roles['control'].update(signal_member=True, signal_usage=True)
        res16 = sm.role_precheck(self.plan, c_pg16_ok)
        self.assertEqual(res16['managed_roles'], ['app'])

        # PG <= 15: NOINHERIT admin with MEMBER succeeds; missing MEMBER fails; INHERIT admin fails admin_managed_edges
        c_pg15_ok = Catalog()
        c_pg15_ok.server_version_num = 150008
        c_pg15_ok.roles['control'].update(signal_member=True, signal_usage=False)
        res15 = sm.role_precheck(self.plan, c_pg15_ok)
        self.assertEqual(res15['managed_roles'], ['app'])

        c_pg15_missing = Catalog()
        c_pg15_missing.server_version_num = 150008
        c_pg15_missing.roles['control'].update(signal_member=False, signal_usage=False)
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SIGNAL_BACKEND_REQUIRED'):
            sm.role_precheck(self.plan, c_pg15_missing)

        c_pg15_inherit = Catalog()
        c_pg15_inherit.server_version_num = 150008
        c_pg15_inherit.roles['control'].update(signal_member=True, signal_usage=True)
        c_pg15_inherit.members = [dict(member='control', parent='app', admin=True, inherit=True, set_option=False)]
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_ADMIN_INHERIT_FORBIDDEN'):
            sm.role_precheck(self.plan, c_pg15_inherit)

    def test_dl124_migrator_public_is_insufficient(self):
        for direct in (['control','reader','app','PUBLIC'], ['control','reader','app']):
            with self.subTest(direct=direct):
                c = Catalog()
                c.dbs['main']['direct'] = direct
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_MIGRATOR_CONNECT_REQUIRED'):
                    sm.role_precheck(self.plan, c)

        c_inh = Catalog()
        c_inh.roles['mig_grp'] = dict(c_inh.roles['migrate'], role='mig_grp', login=False)
        c_inh.members.append(dict(member='migrate', parent='mig_grp', admin=False, inherit=True, set_option=False))
        c_inh.dbs['main']['direct'] = ['control','reader','app','mig_grp']
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_MIGRATOR_CONNECT_REQUIRED'):
            sm.role_precheck(self.plan, c_inh)

        p_web = plan()
        p_web['roles']['migrator'] = 'web_mig'
        p_web['business']['megaui'] = ('web_app', 'main')
        p_web['urls']['megaui'] = 'postgres://web_app:test@pg.invalid/main'
        c_web = Catalog()
        c_web.roles['web_app'] = dict(c_web.roles['app'], role='web_app')
        c_web.roles['web_mig'] = dict(c_web.roles['migrate'], role='web_mig')
        c_web.roles['mig_grp'] = dict(c_web.roles['migrate'], role='mig_grp', login=False)
        c_web.members.extend([
            dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False),
            dict(member='web_mig', parent='mig_grp', admin=False, inherit=True, set_option=False),
        ])
        c_web.dbs['main']['direct'] = ['control','reader','migrate','app','web_app','mig_grp']
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_MIGRATOR_CONNECT_REQUIRED'):
            sm.role_precheck(p_web, c_web)

    def test_dl124_unrelated_database_group_session_and_owner(self):
        for key in ('dependencies','active','direct','owner'):
            with self.subTest(key=key):
                c = Catalog()
                c.roles['group'] = dict(c.roles['app'], role='group', login=False)
                c.roles['parent'] = dict(c.roles['app'], role='parent', login=False)
                c.members.extend([dict(member='app',parent='group',admin=False,inherit=True,set_option=False),dict(member='group',parent='parent',admin=False,inherit=True,set_option=False)])
                c.dbs['B'][key] = 'app' if key=='owner' else ['parent']
                before = copy.deepcopy(c.dbs)
                with self.assertRaisesRegex(sm.Refusal,'EXTERNAL_PG_SHARED_ROLE'):
                    sm.role_precheck(self.plan, c)
                self.assertEqual(before, c.dbs)

    def test_dl124_connectable_template_db_and_active_session_selection(self):
        where = sm.DB_SQL.split('FROM pg_catalog.pg_database', 1)[1]
        self.assertNotIn('template0', where)
        self.assertNotIn('datistemplate', where)
        self.assertNotIn('datallowconn', where)

        c_tpl = Catalog()
        c_tpl.dbs['B'].update(datistemplate=True, datallowconn=True, active=['app'])
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_tpl)

        c_sess = Catalog()
        c_sess.dbs['B'].update(datistemplate=True, datallowconn=False, active=['app'])
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_sess)

        # Idle closed custom template owning objects/dependencies under a managed login
        c_idle_closed = Catalog()
        c_idle_closed.dbs['B'].update(datistemplate=True, datallowconn=False,
                                     active=[], owner='app', dependencies=['app'])
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_idle_closed)

        # Idle connectable custom template with only an ACL link
        c_idle_acl = Catalog()
        c_idle_acl.dbs['B'].update(datistemplate=True, datallowconn=True, active=[],
                                  direct=['control'], dependencies=[], acl=['app=C/control'])
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_idle_acl)

        c_t0_ok = Catalog()
        c_t0_ok.dbs['template0'] = dict(db='template0', owner='control', acl=[], settings=[],
                                        direct=[], active=[], dependencies=[],
                                        datistemplate=True, datallowconn=False)
        res = sm.role_precheck(self.plan, c_t0_ok)
        self.assertEqual(res['managed_roles'], ['app'])

        c_t0_bad = Catalog()
        c_t0_bad.dbs['template0'] = dict(db='template0', owner='app', acl=[], settings=[],
                                         direct=['app'], active=['app'], dependencies=[],
                                         datistemplate=True, datallowconn=True)
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_t0_bad)

    def test_dl124_unrelated_b_idle_non_connect_grants(self):
        for acl in (
            ['control=CTc/control', '=c/control', 'app=C/control'],
            ['control=CTc/control', '=c/control', 'app=T/control'],
        ):
            with self.subTest(acl=acl):
                c = Catalog()
                c.dbs['B'].update(acl=acl, direct=['control', 'PUBLIC'], active=[], dependencies=[])
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
                    sm.role_precheck(self.plan, c)

        c_inh = Catalog()
        c_inh.members.append(dict(member='app', parent='b_priv_grp', admin=False, inherit=True, set_option=False))
        c_inh.dbs['B'].update(acl=['control=CTc/control', '=c/control', 'b_priv_grp=CT/control'],
                              direct=['control', 'PUBLIC'], active=[], dependencies=[])
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_inh)

    def test_dl124_shared_role_membership_grant_to_other_login(self):
        for active_b in ([], ['other']):
            with self.subTest(active_b=active_b):
                c = Catalog()
                c.roles['other'] = dict(c.roles['app'], role='other')
                c.members.append(dict(member='other', parent='app', admin=False, inherit=True, set_option=False))
                c.dbs['B']['active'] = active_b
                before = copy.deepcopy(c.dbs)
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
                    sm.role_precheck(self.plan, c)
                self.assertEqual(before, c.dbs)

        # Granting a managed role to any control/export/migrator/init/owner role is also refused
        for ctrl_role in ('reader', 'migrate'):
            with self.subTest(control_role=ctrl_role):
                c_ctrl = Catalog()
                c_ctrl.members.append(dict(member=ctrl_role, parent='app', admin=False, inherit=True, set_option=False))
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
                    sm.role_precheck(self.plan, c_ctrl)

        for web_ctrl in ('web_mig', 'init', 'webowner'):
            with self.subTest(megaui_control_role=web_ctrl):
                p_web = plan()
                p_web['roles']['migrator'] = 'web_mig'
                p_web['roles']['db_init_admin'] = 'init'
                p_web['owner'] = 'webowner'
                p_web['business']['megaui'] = ('web_app', 'main')
                p_web['urls']['megaui'] = 'postgres://web_app:test@pg.invalid/main'
                c_web = Catalog()
                c_web.roles['web_app'] = dict(c_web.roles['app'], role='web_app')
                c_web.roles['web_mig'] = dict(c_web.roles['migrate'], role='web_mig')
                c_web.roles['init'] = dict(c_web.roles['reader'], role='init')
                c_web.roles['webowner'] = dict(c_web.roles['app'], role='webowner', login=False)
                c_web.members.extend([
                    dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False),
                    dict(member='web_mig', parent='webowner', admin=False, inherit=True, set_option=False),
                    dict(member=web_ctrl, parent='web_app', admin=False, inherit=True, set_option=False),
                ])
                c_web.dbs['main']['direct'] = ['control', 'reader', 'migrate', 'web_mig', 'init',
                                               'webowner', 'app', 'web_app']
                c_web.default_acls['main'] = [
                    {'role': r, 'schema': 'public', 'objtype': objt, 'acl': [f'web_app={bits}/{r}']}
                    for r in ('web_mig', 'webowner') for objt, bits in (('r', 'arwd'), ('S', 'rU'))
                ]
                with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
                    sm.role_precheck(p_web, c_web)

        # Distinct LOGIN object owner allows migrator owner-reachability grant, refuses non-migrator grants
        p_own_login = plan()
        p_own_login['roles']['migrator'] = 'web_mig'
        p_own_login['urls']['migrator'] = 'postgres://web_mig:test@pg.invalid/main'
        p_own_login['roles']['db_init_admin'] = 'init'
        p_own_login['owner'] = 'webowner'
        p_own_login['business']['megaui'] = ('web_app', 'main')
        p_own_login['urls']['megaui'] = 'postgres://web_app:test@pg.invalid/main'
        def _login_owner_cat(extra_edge=None):
            c_own = Catalog()
            c_own.roles['web_app'] = dict(c_own.roles['app'], role='web_app')
            c_own.roles['web_mig'] = dict(c_own.roles['migrate'], role='web_mig')
            c_own.roles['init'] = dict(c_own.roles['reader'], role='init')
            c_own.roles['webowner'] = dict(c_own.roles['app'], role='webowner', login=True)
            c_own.members.extend([
                dict(member='control', parent='web_app', admin=True, inherit=False, set_option=False),
                dict(member='control', parent='webowner', admin=True, inherit=False, set_option=False),
                dict(member='web_mig', parent='webowner', admin=False, inherit=True, set_option=False),
            ])
            if extra_edge:
                c_own.members.append(extra_edge)
            c_own.dbs['main']['direct'] = ['control', 'reader', 'migrate', 'web_mig', 'init', 'app', 'web_app']
            c_own.default_acls['main'] = [
                {'role': r, 'schema': 'public', 'objtype': objt, 'acl': [f'web_app={bits}/{r}']}
                for r in ('web_mig', 'webowner') for objt, bits in (('r', 'arwd'), ('S', 'rU'))
            ]
            return c_own
        res_own_login = sm.role_precheck(p_own_login, _login_owner_cat())
        self.assertEqual(res_own_login['managed_roles'], ['app', 'web_app', 'webowner'])
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(
                p_own_login,
                _login_owner_cat(dict(member='reader', parent='webowner', admin=False, inherit=True, set_option=False)),
            )

        # Stale PG16+ creator ADMIN OPTION grant (INHERIT FALSE) outside managed U {admin} is refused
        c_creator = Catalog()
        c_creator.roles['creator'] = dict(c_creator.roles['control'], role='creator', signal=False)
        c_creator.members.append(dict(member='creator', parent='app', admin=True, inherit=False, set_option=False))
        with self.assertRaisesRegex(sm.Refusal, 'EXTERNAL_PG_SHARED_ROLE'):
            sm.role_precheck(self.plan, c_creator)
