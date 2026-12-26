"""Export checks. Each database's schema, lock, and RLS check runs in one read-only transaction."""
import json
import subprocess

from . import secrets_mgr as sm

SCHEMA = """SELECT n.oid::int8 AS oid, nspname AS schema, has_schema_privilege(current_user, n.oid, 'USAGE') AS allowed
 FROM pg_catalog.pg_namespace n WHERE nspname !~ '^pg_' AND nspname <> 'information_schema' ORDER BY n.oid"""
TABLES = """SELECT c.oid::int8 AS oid, c.relnamespace::int8 AS nspoid, nspname AS schema, relname AS name, relkind AS kind,
 c.relispopulated AS populated, has_table_privilege(current_user, c.oid, 'SELECT') AS selectable,
 relrowsecurity AS rls, relforcerowsecurity AS force, rolbypassrls AS bypass,
 c.relowner=r.oid AS owner FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 JOIN pg_catalog.pg_roles r ON r.rolname=current_user WHERE relkind IN ('r','p','m')
 AND nspname !~ '^pg_' AND nspname <> 'information_schema' ORDER BY c.oid"""
LOCK_DO = """DO $dl$
DECLARE
 rec record;
BEGIN
 FOR rec IN
  SELECT c.oid, nspname AS schema, relname AS name, relkind AS kind, c.relispopulated AS populated
  FROM pg_catalog.pg_class c
  JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
  WHERE relkind IN ('r','p','m')
   AND nspname !~ '^pg_' AND nspname <> 'information_schema'
  ORDER BY c.oid
 LOOP
  IF rec.kind IN ('r', 'p') THEN
   EXECUTE format('LOCK TABLE %I.%I IN ACCESS SHARE MODE NOWAIT', rec.schema, rec.name);
  ELSIF rec.kind = 'm' AND rec.populated THEN
   EXECUTE format('SELECT 1 FROM %I.%I LIMIT 0', rec.schema, rec.name);
  ELSIF rec.kind = 'm' THEN
   PERFORM pg_catalog.pg_relation_size(rec.oid);
  END IF;
 END LOOP;
END
$dl$"""
RESTORE = "SELECT has_database_privilege(current_user, current_database(), 'CREATE') AS create_db"
PREPARED = 'SELECT database, gid FROM pg_prepared_xacts WHERE database = ANY(%s)'
ELIGIBLE_KINDS = ('r', 'p', 'm')


def _require(condition, code='BACKUP_CONSISTENCY_UNPROVABLE'):
    sm.require(condition, code)


def _checked_ident(name):
    try:
        return sm.identifiers([name])
    except sm.Refusal as exc:
        if exc.code == 'INVALID_SECRET':
            raise sm.Refusal('BACKUP_CONSISTENCY_UNPROVABLE') from None
        raise


def _check_snapshot(schemas, tables):
    _require(isinstance(schemas, list) and isinstance(tables, list))
    allowed_schemas = {}
    seen_schema_oids = set()
    for item in schemas:
        _require(isinstance(item, dict)
                 and isinstance(item.get('oid'), int) and not isinstance(item.get('oid'), bool)
                 and item['oid'] > 0
                 and isinstance(item.get('schema'), str)
                 and item.get('allowed') is True)
        _checked_ident(item['schema'])
        _require(item['schema'] not in allowed_schemas and item['oid'] not in seen_schema_oids)
        seen_schema_oids.add(item['oid'])
        allowed_schemas[item['schema']] = item['oid']
    _require('public' in allowed_schemas)
    for table in tables:
        _require(isinstance(table, dict)
                 and isinstance(table.get('oid'), int) and not isinstance(table.get('oid'), bool)
                 and isinstance(table.get('nspoid'), int) and not isinstance(table.get('nspoid'), bool)
                 and table.get('kind') in ELIGIBLE_KINDS
                 and isinstance(table.get('populated'), bool)
                 and isinstance(table.get('schema'), str)
                 and isinstance(table.get('name'), str))
        _checked_ident(table['schema'])
        _checked_ident(table['name'])
        _require(allowed_schemas.get(table['schema']) == table['nspoid'])
        _require(table.get('selectable') is True)
        _require(table.get('rls') is False or table.get('bypass') is True or
                 (table.get('owner') is True and table.get('force') is False))


def _expected_inventory(acl_rows):
    expected_schemas = {}
    oid_to_schema = {}
    for row in acl_rows:
        schema = row.get('schema')
        nspoid = row.get('nspoid')
        sm.require(
            isinstance(schema, str) and bool(schema)
            and type(nspoid) is int and nspoid > 0,
            'EXTERNAL_PG_CATALOG_UNREADABLE',
        )
        if schema in expected_schemas:
            sm.require(expected_schemas[schema] == nspoid, 'EXTERNAL_PG_CATALOG_UNREADABLE')
        if nspoid in oid_to_schema:
            sm.require(oid_to_schema[nspoid] == schema, 'EXTERNAL_PG_CATALOG_UNREADABLE')
        expected_schemas[schema] = nspoid
        oid_to_schema[nspoid] = schema
    expected_tables = set()
    for row in acl_rows:
        relname = row.get('relname')
        if relname is None:
            continue
        kind = row.get('kind')
        reloid = row.get('reloid')
        nspoid = row.get('nspoid')
        sm.require(
            isinstance(relname, str) and bool(relname)
            and isinstance(kind, str) and bool(kind)
            and type(reloid) is int and reloid > 0,
            'EXTERNAL_PG_CATALOG_UNREADABLE',
        )
        if kind in ELIGIBLE_KINDS:
            expected_tables.add((nspoid, row['schema'], reloid, relname, kind))
    return expected_schemas, expected_tables


def check_restore(read, admin, db):
    rows = read(admin, db, RESTORE)
    _require(isinstance(rows, list) and len(rows) == 1
             and isinstance(rows[0], dict) and rows[0].get('create_db') is True)


def check_pending(rows):
    _require(rows == [])


def check_tables(read, export, db, expected_acl=None):
    result = read(export, db, [SCHEMA, TABLES, LOCK_DO, SCHEMA, TABLES])
    _require(isinstance(result, (list, tuple)) and len(result) == 4)
    pre_schemas, pre_tables, post_schemas, post_tables = result
    _check_snapshot(pre_schemas, pre_tables)
    _check_snapshot(post_schemas, post_tables)
    _require(post_schemas == pre_schemas and post_tables == pre_tables)
    if expected_acl is not None:
        expected_schemas, expected_tables = _expected_inventory(expected_acl)
        seen_schema_names = {item['schema'] for item in pre_schemas}
        seen_table_names = {(table['schema'], table['name']) for table in pre_tables}
        expected_table_names = {(schema, relname) for _, schema, _, relname, _ in expected_tables}
        _require(seen_schema_names == set(expected_schemas.keys()) and seen_table_names == expected_table_names)
        seen_schemas = {item['schema']: item['oid'] for item in pre_schemas}
        seen_identities = {
            (table['nspoid'], table['schema'], table['oid'], table['name'], table['kind'])
            for table in pre_tables
        }
        sm.require(
            seen_schemas == expected_schemas and seen_identities == expected_tables,
            'EXTERNAL_PG_CATALOG_CHANGED',
        )


def precheck(values, mode, read, *, dump_args=(), absent_dbs=(), expected_acls=None, expected_dbs=None):
    plan = sm.external_plan(values, mode)
    admin, export = plan['urls']['admin'], plan['urls']['export']
    allowed_absent = sm.allowed_absent_dbs(plan, absent_dbs)
    existing_dbs = [db for db in plan['managed_dbs'] if db not in allowed_absent]
    if expected_acls is not None:
        _require(set(existing_dbs) <= expected_acls.keys())
    _require(not isinstance(dump_args, (str, bytes)))
    try:
        args = tuple(dump_args)
    except TypeError:
        raise sm.Refusal('BACKUP_CONSISTENCY_UNPROVABLE') from None
    _require(all(isinstance(arg, str) for arg in args))
    _require(not any('--enable-row-security'.startswith(arg.split('=')[0]) and len(arg) > 2 for arg in args))
    # TODO(DL-105): pass actual pg_dump argv through external_preflight(..., dump_args=...)
    try:
        for db in existing_dbs:
            check_tables(read, export, db, expected_acl=expected_acls[db] if expected_acls is not None else None)
            check_restore(read, admin, db)
        instances = sm._db_catalog(read(admin, 'postgres', sm.DB_SQL))
        sm.require(all(db not in instances for db in allowed_absent), 'EXTERNAL_PG_CATALOG_CHANGED')
        sm.require('postgres' in instances and set(existing_dbs) <= instances.keys(),
                   'EXTERNAL_PG_CATALOG_CHANGED')
        if expected_dbs is not None:
            sm.require({db: sm._stable_db_row(r) for db, r in instances.items()}
                       == {db: sm._stable_db_row(r) for db, r in expected_dbs.items()},
                       'EXTERNAL_PG_CATALOG_CHANGED')
        check_pending(read(admin, 'postgres', PREPARED, (list(plan['managed_dbs']),)))
    except sm.Refusal as exc:
        if exc.code == 'PROBE_FAILED':
            raise sm.Refusal('BACKUP_CONSISTENCY_UNPROVABLE') from None
        raise
    except (json.JSONDecodeError, OSError, subprocess.SubprocessError, UnicodeError, RuntimeError):
        raise sm.Refusal('BACKUP_CONSISTENCY_UNPROVABLE') from None
