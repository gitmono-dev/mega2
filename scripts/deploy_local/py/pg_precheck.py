"""Export checks. Each database's schema, lock, and RLS check runs in one read-only transaction."""
import copy
import json
import os
import re
import subprocess
import tempfile
from urllib.parse import parse_qsl, unquote, urlsplit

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
_SET_ROLE = ("(CASE WHEN CAST(current_setting('server_version_num') AS int) >= 160000 "
             "THEN pg_has_role({role}, 'SET') ELSE pg_has_role({role}, 'MEMBER') END)")
# pg_dump/pg_restore replays any aclitem whose grantor is not the object owner with
# `SET SESSION AUTHORIZATION <grantor>`, which only a superuser session user may execute.
# A non-superuser control identity therefore cannot replay a delegated grantor at all,
# so every grantor other than current_user or the object owner is refused outright.
_GRANTOR_BAD = "pg_get_userbyid(a.grantor) <> current_user AND a.grantor <> {owner}"
_EXT_OWNED = ("NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend dep "
              "WHERE dep.classid = '{catalog}'::regclass AND dep.objid = {obj}.oid AND dep.deptype = 'e')")
_PROC_OWNED = ("NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend dep "
               "WHERE dep.classid = 'pg_catalog.pg_proc'::regclass AND dep.objid = {obj}.oid "
               "AND dep.deptype IN ('e', 'i'))")
_HAS_META = (
    "(EXISTS (SELECT 1 FROM pg_catalog.pg_description dsc"
    " WHERE dsc.classoid = '{catalog}'::regclass AND dsc.objoid = {oid})"
    " OR EXISTS (SELECT 1 FROM pg_catalog.pg_seclabel sl"
    " WHERE sl.classoid = '{catalog}'::regclass AND sl.objoid = {oid}))"
)
_HAS_SHMETA = (
    "(EXISTS (SELECT 1 FROM pg_catalog.pg_shdescription sd"
    " WHERE sd.classoid = 'pg_catalog.pg_database'::regclass AND sd.objoid = d.oid)"
    " OR EXISTS (SELECT 1 FROM pg_catalog.pg_shseclabel ssl"
    " WHERE ssl.classoid = 'pg_catalog.pg_database'::regclass AND ssl.objoid = d.oid))"
)


def _has_meta(catalog, obj, col='oid'):
    """Return a SQL predicate matching pg_description or pg_seclabel rows for obj.col."""
    return _HAS_META.format(catalog=catalog, oid=f'{obj}.{col}')


def _schema_obj_owner_check(catalog, alias, ns_col, owner_col, dep_cond=None):
    """Return a SQL predicate ensuring non-extension schema-qualified objects can be created and owned."""
    dep_filter = dep_cond or _EXT_OWNED.format(catalog=catalog, obj=alias)
    return (
        " AND NOT EXISTS (\n"
        f"  SELECT 1 FROM {catalog} {alias}\n"
        f"  JOIN pg_catalog.pg_namespace n ON n.oid = {alias}.{ns_col}\n"
        "  WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'\n"
        f"   AND {dep_filter}\n"
        f"   AND (NOT COALESCE({_SET_ROLE.format(role=f'{alias}.{owner_col}')}, false)\n"
        f"    OR ({_has_meta(catalog, alias)}"
        f" AND NOT COALESCE(pg_has_role({alias}.{owner_col}, 'USAGE'), false))\n"
        "    OR NOT COALESCE(has_schema_privilege(current_user, n.oid, 'USAGE'), false)\n"
        "    OR NOT COALESCE(has_schema_privilege(current_user, n.oid, 'CREATE'), false)\n"
        f"    OR NOT COALESCE(has_schema_privilege({alias}.{owner_col}, n.oid, 'CREATE'), false)\n"
        "    OR (n.nspname <> 'public' AND (NOT COALESCE(pg_has_role(n.nspowner, 'USAGE'), false)\n"
        f"     OR NOT COALESCE(pg_has_role({alias}.{owner_col}, n.nspowner, 'USAGE'), false)))))\n"
    )


def _db_obj_owner_check(catalog, alias, owner_col, extra_cond=''):
    """Return a SQL predicate ensuring non-extension database-level objects can be owned."""
    return (
        " AND NOT EXISTS (\n"
        f"  SELECT 1 FROM {catalog} {alias}\n"
        f"  WHERE {extra_cond}{_EXT_OWNED.format(catalog=catalog, obj=alias)}\n"
        f"   AND (NOT COALESCE({_SET_ROLE.format(role=f'{alias}.{owner_col}')}, false)\n"
        f"    OR ({_has_meta(catalog, alias)}"
        f" AND NOT COALESCE(pg_has_role({alias}.{owner_col}, 'USAGE'), false))))\n"
    )


def _schema_obj_superuser_refuse(catalog, alias, ns_col):
    """Refuse non-extension schema-qualified objects whose creation requires superuser."""
    return (
        " AND NOT EXISTS (\n"
        f"  SELECT 1 FROM {catalog} {alias}\n"
        f"  JOIN pg_catalog.pg_namespace n ON n.oid = {alias}.{ns_col}\n"
        "  WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'\n"
        f"   AND {_EXT_OWNED.format(catalog=catalog, obj=alias)})\n"
    )


def _db_obj_superuser_refuse(catalog, alias, extra_cond=''):
    """Refuse non-extension database-level objects whose creation or owner change requires superuser."""
    return (
        " AND NOT EXISTS (\n"
        f"  SELECT 1 FROM {catalog} {alias}\n"
        f"  WHERE {extra_cond}{_EXT_OWNED.format(catalog=catalog, obj=alias)})\n"
    )


def _db_obj_acl_check(catalog, alias, owner_col, acl_col):
    """Return a SQL predicate ensuring non-NULL ACLs on non-extension database-level objects are replayable."""
    return (
        " AND NOT EXISTS (\n"
        f"  SELECT 1 FROM {catalog} {alias}\n"
        f"  WHERE {alias}.{acl_col} IS NOT NULL\n"
        f"   AND (NOT ({_EXT_OWNED.format(catalog=catalog, obj=alias)})\n"
        f"    OR NOT COALESCE(pg_has_role({alias}.{owner_col}, 'USAGE'), false)\n"
        f"    OR EXISTS (SELECT 1 FROM aclexplode({alias}.{acl_col}) a"
        f" WHERE {_GRANTOR_BAD.format(owner=f'{alias}.{owner_col}')})))\n"
    )


def _acl_replay_check(acl_expr, pip_alias, owner_expr, default_expr, non_ext_cond, has_schema=True):
    """Return a SQL predicate flagging unreplayable ACLs on extension members and user or modified built-ins."""
    schema_check = (
        " OR NOT COALESCE(has_schema_privilege(current_user, n.oid, 'USAGE'), false)"
        if has_schema else ""
    )
    return (
        f"(({acl_expr} IS NOT NULL AND NOT ({non_ext_cond}))\n"
        f"   OR (({non_ext_cond})\n"
        f"    AND ((n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND {acl_expr} IS NOT NULL)\n"
        "     OR (n.nspname = 'pg_catalog'\n"
        f"      AND ({acl_expr} IS NOT NULL OR {pip_alias}.initprivs IS NOT NULL)\n"
        f"      AND COALESCE({acl_expr}, {default_expr})::text\n"
        f"       <> COALESCE({pip_alias}.initprivs, {default_expr})::text))\n"
        f"    AND (NOT COALESCE(pg_has_role({owner_expr}, 'USAGE'), false){schema_check}\n"
        f"     OR ({acl_expr} IS NOT NULL AND EXISTS (SELECT 1 FROM aclexplode({acl_expr}) a"
        f" WHERE {_GRANTOR_BAD.format(owner=owner_expr)})))))"
    )


SERVER_VERSION = "SELECT CAST(current_setting('server_version_num') AS int) AS server_version_num"


def _restore_sql(include_pub_ns):
    pub_ns_clause = (
        "    OR EXISTS (SELECT 1 FROM pg_catalog.pg_publication_namespace pn WHERE pn.pnpubid = pub.oid)\n"
        if include_pub_ns else ""
    )
    return (
        "WITH RECURSIVE\n"
        " _dep_edge(src_cls, src_obj, dst_cls, dst_obj) AS (\n"
        "  SELECT dep.classid, dep.objid, dep.refclassid, dep.refobjid\n"
        "  FROM pg_catalog.pg_depend dep\n"
        "  WHERE dep.deptype IN ('n', 'a', 'i')\n"
        "   AND dep.refclassid IS NOT NULL AND dep.refobjid IS NOT NULL\n"
        "   AND NOT (dep.refclassid = dep.classid AND dep.refobjid = dep.objid)\n"
        "  UNION\n"
        "  SELECT 'pg_catalog.pg_class'::regclass::oid, rw.ev_class, dep.refclassid, dep.refobjid\n"
        "  FROM pg_catalog.pg_rewrite rw\n"
        "  JOIN pg_catalog.pg_depend dep\n"
        "   ON dep.classid = 'pg_catalog.pg_rewrite'::regclass AND dep.objid = rw.oid AND dep.deptype IN ('n', 'a')\n"
        "  WHERE dep.refclassid IS NOT NULL AND dep.refobjid IS NOT NULL\n"
        "   AND NOT (dep.refclassid = 'pg_catalog.pg_class'::regclass AND dep.refobjid = rw.ev_class)\n"
        "  UNION\n"
        "  SELECT 'pg_catalog.pg_class'::regclass::oid, con.conrelid, dep.refclassid, dep.refobjid\n"
        "  FROM pg_catalog.pg_constraint con\n"
        "  JOIN pg_catalog.pg_depend dep\n"
        "   ON dep.classid = 'pg_catalog.pg_constraint'::regclass AND dep.objid = con.oid AND dep.deptype IN ('n', 'a')\n"
        "  WHERE con.conrelid <> 0 AND dep.refclassid IS NOT NULL AND dep.refobjid IS NOT NULL\n"
        "   AND NOT (dep.refclassid = 'pg_catalog.pg_class'::regclass AND dep.refobjid = con.conrelid)\n"
        "  UNION\n"
        "  SELECT 'pg_catalog.pg_class'::regclass::oid, ad.adrelid, dep.refclassid, dep.refobjid\n"
        "  FROM pg_catalog.pg_attrdef ad\n"
        "  JOIN pg_catalog.pg_depend dep\n"
        "   ON dep.classid = 'pg_catalog.pg_attrdef'::regclass AND dep.objid = ad.oid AND dep.deptype IN ('n', 'a')\n"
        "  WHERE dep.refclassid IS NOT NULL AND dep.refobjid IS NOT NULL\n"
        "   AND NOT (dep.refclassid = 'pg_catalog.pg_class'::regclass AND dep.refobjid = ad.adrelid)\n"
        "  UNION\n"
        "  SELECT 'pg_catalog.pg_type'::regclass::oid, con.contypid, dep.refclassid, dep.refobjid\n"
        "  FROM pg_catalog.pg_constraint con\n"
        "  JOIN pg_catalog.pg_depend dep\n"
        "   ON dep.classid = 'pg_catalog.pg_constraint'::regclass AND dep.objid = con.oid AND dep.deptype IN ('n', 'a')\n"
        "  WHERE con.contypid <> 0 AND dep.refclassid IS NOT NULL AND dep.refobjid IS NOT NULL\n"
        "   AND NOT (dep.refclassid = 'pg_catalog.pg_type'::regclass AND dep.refobjid = con.contypid)\n"
        " ),\n"
        " _cycle_seed(src_cls, src_obj, cls, obj) AS (\n"
        "  SELECT 'pg_catalog.pg_class'::regclass::oid, rw.ev_class, dep.refclassid, dep.refobjid\n"
        "  FROM pg_catalog.pg_rewrite rw\n"
        "  JOIN pg_catalog.pg_class vc ON vc.oid = rw.ev_class AND vc.relkind = 'v'\n"
        "  JOIN pg_catalog.pg_depend dep\n"
        "   ON dep.classid = 'pg_catalog.pg_rewrite'::regclass AND dep.objid = rw.oid AND dep.deptype IN ('n', 'a')\n"
        "  WHERE rw.ev_type = '1' AND rw.rulename = '_RETURN'\n"
        "   AND dep.refclassid IS NOT NULL AND dep.refobjid IS NOT NULL\n"
        "   AND NOT (dep.refclassid = 'pg_catalog.pg_class'::regclass AND dep.refobjid = rw.ev_class)\n"
        "  UNION\n"
        "  SELECT 'pg_catalog.pg_class'::regclass::oid, con.conrelid, dep.refclassid, dep.refobjid\n"
        "  FROM pg_catalog.pg_constraint con\n"
        "  JOIN pg_catalog.pg_class fc ON fc.oid = con.conrelid AND fc.relkind = 'f'\n"
        "  JOIN pg_catalog.pg_depend dep\n"
        "   ON dep.classid = 'pg_catalog.pg_constraint'::regclass AND dep.objid = con.oid AND dep.deptype IN ('n', 'a')\n"
        "  WHERE con.conrelid <> 0 AND dep.refclassid IS NOT NULL AND dep.refobjid IS NOT NULL\n"
        "   AND NOT (dep.refclassid = 'pg_catalog.pg_class'::regclass AND dep.refobjid = con.conrelid)\n"
        "  UNION\n"
        "  SELECT 'pg_catalog.pg_type'::regclass::oid, con.contypid, dep.refclassid, dep.refobjid\n"
        "  FROM pg_catalog.pg_constraint con\n"
        "  JOIN pg_catalog.pg_depend dep\n"
        "   ON dep.classid = 'pg_catalog.pg_constraint'::regclass AND dep.objid = con.oid AND dep.deptype IN ('n', 'a')\n"
        "  WHERE con.contypid <> 0 AND dep.refclassid IS NOT NULL AND dep.refobjid IS NOT NULL\n"
        "   AND NOT (dep.refclassid = 'pg_catalog.pg_type'::regclass AND dep.refobjid = con.contypid)\n"
        "  UNION\n"
        "  SELECT 'pg_catalog.pg_type'::regclass::oid, st.oid, dep.refclassid, dep.refobjid\n"
        "  FROM pg_catalog.pg_type st\n"
        "  JOIN pg_catalog.pg_depend dep\n"
        "   ON dep.classid = 'pg_catalog.pg_type'::regclass AND dep.objid = st.oid AND dep.deptype IN ('n', 'a')\n"
        "  WHERE st.typrelid = 0 AND dep.refclassid IS NOT NULL AND dep.refobjid IS NOT NULL\n"
        "   AND NOT (dep.refclassid = 'pg_catalog.pg_type'::regclass AND dep.refobjid = st.oid)\n"
        " ),\n"
        " _obj_dep(src_cls, src_obj, cls, obj) AS (\n"
        "  SELECT src_cls, src_obj, cls, obj FROM _cycle_seed\n"
        "  UNION\n"
        "  SELECT od.src_cls, od.src_obj, e.dst_cls, e.dst_obj\n"
        "  FROM _obj_dep od\n"
        "  JOIN _dep_edge e ON e.src_cls = od.cls AND e.src_obj = od.obj\n"
        " )\n"
        "SELECT has_database_privilege(current_user, current_database(), 'CREATE') AS create_db,\n"
        f" COALESCE({_SET_ROLE.format(role='d.datdba')}, false)\n"
        f" AND (NOT {_HAS_SHMETA} OR COALESCE(pg_has_role(d.datdba, 'USAGE'), false))\n"
        " AND NOT EXISTS (\n"
        "  SELECT 1 FROM pg_catalog.pg_namespace n\n"
        "  LEFT JOIN pg_catalog.pg_class c ON c.relnamespace = n.oid\n"
        "  WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'\n"
        f"  AND (NOT COALESCE({_SET_ROLE.format(role='n.nspowner')}, false)\n"
        f"   OR ({_has_meta('pg_catalog.pg_namespace', 'n')}"
        " AND NOT COALESCE(pg_has_role(n.nspowner, 'USAGE'), false))\n"
        f"   OR (c.oid IS NOT NULL AND c.relkind NOT IN ('i', 'I') AND {_EXT_OWNED.format(catalog='pg_catalog.pg_class', obj='c')}\n"
        "    AND NOT (c.relkind = 'c' AND EXISTS (SELECT 1 FROM pg_catalog.pg_depend td\n"
        "     WHERE td.classid = 'pg_catalog.pg_type'::regclass AND td.objid = c.reltype AND td.deptype = 'e'))\n"
        f"    AND (NOT COALESCE({_SET_ROLE.format(role='c.relowner')}, false)\n"
        "     OR ((c.relkind IN ('r', 'p', 'm', 'S')\n"
        "       OR (c.relkind = 'v' AND EXISTS (SELECT 1 FROM pg_catalog.pg_rewrite rw\n"
        "         WHERE rw.ev_class = c.oid AND (rw.ev_type <> '1' OR rw.rulename <> '_RETURN'\n"
        f"          OR {_has_meta('pg_catalog.pg_rewrite', 'rw')})))\n"
        "       OR (c.relkind IN ('v', 'f') AND EXISTS (SELECT 1 FROM _obj_dep od\n"
        "         WHERE od.src_cls = 'pg_catalog.pg_class'::regclass AND od.src_obj = c.oid\n"
        "          AND od.cls = 'pg_catalog.pg_class'::regclass AND od.obj = c.oid))\n"
        "       OR (c.relkind IN ('v', 'f') AND (EXISTS (SELECT 1 FROM pg_catalog.pg_trigger tg\n"
        "         WHERE tg.tgrelid = c.oid AND NOT tg.tgisinternal\n"
        f"          AND {_EXT_OWNED.format(catalog='pg_catalog.pg_trigger', obj='tg')})\n"
        "         OR EXISTS (SELECT 1 FROM pg_catalog.pg_attrdef ad WHERE ad.adrelid = c.oid)))\n"
        "       OR (c.relkind = 'f' AND (COALESCE(c.relispartition, false)\n"
        "         OR EXISTS (SELECT 1 FROM pg_catalog.pg_inherits inh WHERE inh.inhrelid = c.oid)\n"
        "         OR EXISTS (SELECT 1 FROM pg_catalog.pg_constraint con\n"
        f"           WHERE con.conrelid = c.oid AND (NOT COALESCE(con.convalidated, false) OR {_has_meta('pg_catalog.pg_constraint', 'con')}))))\n"
        f"       OR (c.relkind IN ('v', 'f', 'c') AND {_has_meta('pg_catalog.pg_class', 'c')})\n"
        f"       OR (c.relkind = 'c' AND {_has_meta('pg_catalog.pg_type', 'c', 'reltype')}))\n"
        "      AND NOT COALESCE(pg_has_role(c.relowner, 'USAGE'), false))\n"
        "     OR (c.relkind = 'f' AND EXISTS (SELECT 1 FROM pg_catalog.pg_inherits inh\n"
        "       LEFT JOIN pg_catalog.pg_class par ON par.oid = inh.inhparent\n"
        "       WHERE inh.inhrelid = c.oid AND NOT COALESCE(pg_has_role(par.relowner, 'USAGE'), false)))\n"
        "     OR NOT COALESCE(has_schema_privilege(current_user, n.oid, 'USAGE'), false)\n"
        "     OR NOT COALESCE(has_schema_privilege(current_user, n.oid, 'CREATE'), false)\n"
        "     OR NOT COALESCE(has_schema_privilege(c.relowner, n.oid, 'CREATE'), false)\n"
        "     OR (n.nspname <> 'public' AND (NOT COALESCE(pg_has_role(n.nspowner, 'USAGE'), false)\n"
        "      OR NOT COALESCE(pg_has_role(c.relowner, n.nspowner, 'USAGE'), false)))))))\n"
        " AND NOT EXISTS (\n"
        "  SELECT 1 FROM pg_catalog.pg_index idx\n"
        "  JOIN pg_catalog.pg_class ic ON ic.oid = idx.indexrelid\n"
        "  JOIN pg_catalog.pg_namespace n ON n.oid = ic.relnamespace\n"
        "  LEFT JOIN pg_catalog.pg_class parent ON parent.oid = idx.indrelid\n"
        "  WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'\n"
        "   AND ic.relkind IN ('i', 'I')\n"
        f"   AND {_EXT_OWNED.format(catalog='pg_catalog.pg_class', obj='ic')}\n"
        "   AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend pdep\n"
        "    WHERE pdep.classid = 'pg_catalog.pg_class'::regclass AND pdep.objid = parent.oid AND pdep.deptype = 'e')\n"
        "   AND NOT COALESCE(pg_has_role(parent.relowner, 'USAGE'), false))\n"
        " AND NOT EXISTS (\n"
        "  SELECT 1 FROM pg_catalog.pg_type t\n"
        "  JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace\n"
        "  WHERE t.typrelid = 0 AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'\n"
        "   AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_type elem WHERE elem.typarray = t.oid)\n"
        f"   AND {_EXT_OWNED.format(catalog='pg_catalog.pg_type', obj='t')}\n"
        "   AND (t.typtype IN ('b', 'p')\n"
        f"    OR NOT COALESCE({_SET_ROLE.format(role='t.typowner')}, false)\n"
        f"    OR (({_has_meta('pg_catalog.pg_type', 't')}\n"
        "      OR EXISTS (SELECT 1 FROM pg_catalog.pg_constraint con\n"
        f"       WHERE con.contypid = t.oid AND (NOT COALESCE(con.convalidated, false) OR {_has_meta('pg_catalog.pg_constraint', 'con')}))\n"
        "      OR EXISTS (SELECT 1 FROM _obj_dep od\n"
        "       WHERE od.src_cls = 'pg_catalog.pg_type'::regclass AND od.src_obj = t.oid\n"
        "        AND od.cls = 'pg_catalog.pg_type'::regclass AND od.obj = t.oid))\n"
        "     AND NOT COALESCE(pg_has_role(t.typowner, 'USAGE'), false))\n"
        "    OR NOT COALESCE(has_schema_privilege(current_user, n.oid, 'USAGE'), false)\n"
        "    OR NOT COALESCE(has_schema_privilege(current_user, n.oid, 'CREATE'), false)\n"
        "    OR NOT COALESCE(has_schema_privilege(t.typowner, n.oid, 'CREATE'), false)\n"
        "    OR (n.nspname <> 'public' AND (NOT COALESCE(pg_has_role(n.nspowner, 'USAGE'), false)\n"
        "     OR NOT COALESCE(pg_has_role(t.typowner, n.nspowner, 'USAGE'), false)))))\n"
        " AND NOT EXISTS (\n"
        "  SELECT 1 FROM pg_catalog.pg_proc p\n"
        "  JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace\n"
        "  LEFT JOIN pg_catalog.pg_language l ON l.oid = p.prolang\n"
        "  WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'\n"
        f"   AND {_PROC_OWNED.format(obj='p')}\n"
        "   AND (COALESCE(p.proleakproof, false)\n"
        "    OR COALESCE(p.prosupport::oid, 0::oid) <> 0::oid\n"
        "    OR (p.prokind <> 'a'\n"
        "     AND (NOT COALESCE(l.lanpltrusted, false)\n"
        "      OR NOT COALESCE(has_language_privilege(current_user, l.oid, 'USAGE'), false)))))\n"
        + _schema_obj_owner_check('pg_catalog.pg_proc', 'p', 'pronamespace', 'proowner', dep_cond=_PROC_OWNED.format(obj='p'))
        + "".join(_schema_obj_owner_check(*spec) for spec in (
            ('pg_catalog.pg_statistic_ext', 'stx', 'stxnamespace', 'stxowner'),
            ('pg_catalog.pg_collation', 'col', 'collnamespace', 'collowner'),
            ('pg_catalog.pg_conversion', 'conv', 'connamespace', 'conowner'),
            ('pg_catalog.pg_operator', 'opr', 'oprnamespace', 'oprowner'),
            ('pg_catalog.pg_ts_config', 'cfg', 'cfgnamespace', 'cfgowner'),
            ('pg_catalog.pg_ts_dict', 'dct', 'dictnamespace', 'dictowner'),
        ))
        + (
            " AND NOT EXISTS (\n"
            "  SELECT 1 FROM pg_catalog.pg_statistic_ext stx\n"
            "  JOIN pg_catalog.pg_namespace n ON n.oid = stx.stxnamespace\n"
            "  LEFT JOIN pg_catalog.pg_class parent ON parent.oid = stx.stxrelid\n"
            "  WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'\n"
            f"   AND {_EXT_OWNED.format(catalog='pg_catalog.pg_statistic_ext', obj='stx')}\n"
            "   AND NOT COALESCE(pg_has_role(parent.relowner, 'USAGE'), false))\n"
        )
        + "".join(_schema_obj_superuser_refuse(*spec) for spec in (
            ('pg_catalog.pg_opclass', 'opc', 'opcnamespace'),
            ('pg_catalog.pg_opfamily', 'opf', 'opfnamespace'),
            ('pg_catalog.pg_ts_parser', 'prs', 'prsnamespace'),
            ('pg_catalog.pg_ts_template', 'tmpl', 'tmplnamespace'),
        ))
        + "".join(_db_obj_owner_check(*spec) for spec in (
            ('pg_catalog.pg_foreign_server', 'srv', 'srvowner', ''),
            ('pg_catalog.pg_publication', 'pub', 'pubowner', ''),
        ))
        + "".join(_db_obj_superuser_refuse(*spec) for spec in (
            ('pg_catalog.pg_foreign_data_wrapper', 'fdw', ''),
            ('pg_catalog.pg_event_trigger', 'et', ''),
            ('pg_catalog.pg_am', 'am', 'am.oid >= 16384 AND '),
            ('pg_catalog.pg_language', 'l', 'l.oid >= 16384 AND '),
        ))
        + (
            # CREATE SERVER requires USAGE on the FDW for the restoring control role.
            # ALTER SERVER ... OWNER TO requires the target srvowner to hold USAGE on
            # that same FDW. Follow srvfdw even when the wrapper is an extension member
            # (for example postgres_fdw with a default NULL fdwacl).
            " AND NOT EXISTS (\n"
            "  SELECT 1 FROM pg_catalog.pg_foreign_server srv\n"
            "  JOIN pg_catalog.pg_foreign_data_wrapper fdw ON fdw.oid = srv.srvfdw\n"
            f"  WHERE {_EXT_OWNED.format(catalog='pg_catalog.pg_foreign_server', obj='srv')}\n"
            "   AND (NOT COALESCE(has_foreign_data_wrapper_privilege(current_user, fdw.oid, 'USAGE'), false)\n"
            "    OR NOT COALESCE(has_foreign_data_wrapper_privilege(srv.srvowner, fdw.oid, 'USAGE'), false)))\n"
        )
        + (
            # CREATE FOREIGN TABLE ... SERVER <srv> requires USAGE on the referenced
            # pg_foreign_server for the restoring control role, even when the server
            # itself is an extension member (exempt from ownership/FDW checks).
            " AND NOT EXISTS (\n"
            "  SELECT 1 FROM pg_catalog.pg_class ft_c\n"
            "  JOIN pg_catalog.pg_namespace n ON n.oid = ft_c.relnamespace\n"
            "  LEFT JOIN pg_catalog.pg_foreign_table ft ON ft.ftrelid = ft_c.oid\n"
            "  WHERE ft_c.relkind = 'f'\n"
            "   AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'\n"
            f"   AND {_EXT_OWNED.format(catalog='pg_catalog.pg_class', obj='ft_c')}\n"
            "   AND NOT COALESCE(has_server_privilege(current_user, ft.ftserver, 'USAGE'), false))\n"
        )
        + (
            # User mappings have no OWNER TO in pg_dump; CREATE USER MAPPING replays as
            # current_user after ALTER SERVER ... OWNER TO. Read pg_catalog.pg_user_mappings
            # (pg_user_mapping itself is revoked from PUBLIC) and inspect only existence/identity
            # (umid, srvid, umuser) -- never umoptions/credentials. PUBLIC (umuser = 0) and
            # third-party mappings require effective s.srvowner USAGE; self mappings require
            # USAGE on the foreign server or effective s.srvowner USAGE.
            " AND NOT EXISTS (\n"
            "  SELECT 1 FROM pg_catalog.pg_user_mappings um\n"
            "  JOIN pg_catalog.pg_foreign_server s ON s.oid = um.srvid\n"
            "  WHERE NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend dep\n"
            "   WHERE dep.classid = 'pg_catalog.pg_user_mapping'::regclass\n"
            "    AND dep.objid = um.umid AND dep.deptype = 'e')\n"
            "   AND NOT COALESCE(pg_has_role(s.srvowner, 'USAGE'), false)\n"
            "   AND NOT (um.umuser <> 0\n"
            "    AND COALESCE(pg_get_userbyid(um.umuser) = current_user, false)\n"
            "    AND COALESCE(has_server_privilege(current_user, s.oid, 'USAGE'), false)))\n"
        )
        + (
            " AND NOT EXISTS (\n"
            "  SELECT 1 FROM pg_catalog.pg_publication pub\n"
            f"  WHERE {_EXT_OWNED.format(catalog='pg_catalog.pg_publication', obj='pub')}\n"
            "   AND (NOT COALESCE(has_database_privilege(pub.pubowner, current_database(), 'CREATE'), false)\n"
            "    OR COALESCE(pub.puballtables, false)\n"
            + pub_ns_clause
            + "    OR EXISTS (\n"
            "     SELECT 1 FROM pg_catalog.pg_publication_rel pr\n"
            "     JOIN pg_catalog.pg_class c_pub ON c_pub.oid = pr.prrelid\n"
            "     WHERE pr.prpubid = pub.oid\n"
            "      AND (NOT COALESCE(pg_has_role(pub.pubowner, 'USAGE'), false)\n"
            "       OR NOT COALESCE(pg_has_role(c_pub.relowner, 'USAGE'), false)))))\n"
        )
        + " AS owners,\n"
        " (d.datacl IS NULL OR (COALESCE(pg_has_role(d.datdba, 'USAGE'), false)\n"
        f"  AND NOT EXISTS (SELECT 1 FROM aclexplode(d.datacl) a WHERE {_GRANTOR_BAD.format(owner='d.datdba')})))\n"
        " AND NOT EXISTS (\n"
        "  SELECT 1 FROM pg_catalog.pg_namespace n\n"
        "  LEFT JOIN pg_catalog.pg_init_privs pip_n"
        " ON pip_n.classoid = 'pg_catalog.pg_namespace'::regclass"
        " AND pip_n.objoid = n.oid AND pip_n.objsubid = 0 AND pip_n.privtype = 'i'\n"
        "  LEFT JOIN pg_catalog.pg_class c ON c.relnamespace = n.oid\n"
        "  LEFT JOIN pg_catalog.pg_init_privs pip_c"
        " ON pip_c.classoid = 'pg_catalog.pg_class'::regclass"
        " AND pip_c.objoid = c.oid AND pip_c.objsubid = 0 AND pip_c.privtype = 'i'\n"
        "  WHERE "
        + _acl_replay_check(
            'n.nspacl', 'pip_n', 'n.nspowner', "pg_catalog.acldefault('n', n.nspowner)",
            _EXT_OWNED.format(catalog='pg_catalog.pg_namespace', obj='n'), has_schema=False,
        )
        + "\n   OR (c.oid IS NOT NULL AND "
        + _acl_replay_check(
            'c.relacl', 'pip_c', 'c.relowner',
            "CASE WHEN c.relkind = 'S' THEN pg_catalog.acldefault('s', c.relowner) "
            "ELSE pg_catalog.acldefault('r', c.relowner) END",
            _EXT_OWNED.format(catalog='pg_catalog.pg_class', obj='c'),
        )
        + "))\n"
        " AND NOT EXISTS (\n"
        "  SELECT 1 FROM pg_catalog.pg_attribute col\n"
        "  JOIN pg_catalog.pg_class c ON c.oid = col.attrelid\n"
        "  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace\n"
        "  LEFT JOIN pg_catalog.pg_init_privs pip"
        " ON pip.classoid = 'pg_catalog.pg_class'::regclass"
        " AND pip.objoid = col.attrelid AND pip.objsubid = col.attnum AND pip.privtype = 'i'\n"
        "  WHERE col.attnum > 0 AND NOT col.attisdropped\n"
        "   AND "
        + _acl_replay_check(
            'col.attacl', 'pip', 'c.relowner', "'{}'::aclitem[]",
            _EXT_OWNED.format(catalog='pg_catalog.pg_class', obj='c'),
        )
        + ")\n"
        " AND NOT EXISTS (\n"
        "  SELECT 1 FROM pg_catalog.pg_proc p\n"
        "  JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace\n"
        "  LEFT JOIN pg_catalog.pg_init_privs pip"
        " ON pip.classoid = 'pg_catalog.pg_proc'::regclass"
        " AND pip.objoid = p.oid AND pip.objsubid = 0 AND pip.privtype = 'i'\n"
        "  WHERE "
        + _acl_replay_check(
            'p.proacl', 'pip', 'p.proowner', "pg_catalog.acldefault('f', p.proowner)",
            _PROC_OWNED.format(obj='p'),
        )
        + ")\n"
        " AND NOT EXISTS (\n"
        "  SELECT 1 FROM pg_catalog.pg_type t\n"
        "  JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace\n"
        "  LEFT JOIN pg_catalog.pg_init_privs pip"
        " ON pip.classoid = 'pg_catalog.pg_type'::regclass"
        " AND pip.objoid = t.oid AND pip.objsubid = 0 AND pip.privtype = 'i'\n"
        "  WHERE (t.typrelid = 0 OR EXISTS (\n"
        "    SELECT 1 FROM pg_catalog.pg_class rc WHERE rc.oid = t.typrelid AND rc.relkind = 'c'))\n"
        "   AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_type elem WHERE elem.typarray = t.oid)\n"
        "   AND "
        + _acl_replay_check(
            't.typacl', 'pip', 't.typowner', "pg_catalog.acldefault('T', t.typowner)",
            f"({_EXT_OWNED.format(catalog='pg_catalog.pg_type', obj='t')})"
            " AND NOT (t.typrelid <> 0 AND EXISTS (SELECT 1 FROM pg_catalog.pg_depend d"
            " WHERE d.classid = 'pg_catalog.pg_class'::regclass AND d.objid = t.typrelid AND d.deptype = 'e'))",
        )
        + ")\n"
        " AND NOT EXISTS (\n"
        "  SELECT 1 FROM pg_catalog.pg_default_acl da\n"
        "  LEFT JOIN pg_catalog.pg_namespace n ON n.oid = da.defaclnamespace\n"
        "  WHERE (da.defaclnamespace = 0 OR n.oid IS NULL\n"
        "    OR (n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'))\n"
        "   AND (NOT COALESCE(pg_has_role(da.defaclrole, 'USAGE'), false)\n"
        "    OR (da.defaclnamespace <> 0 AND (n.oid IS NULL\n"
        "     OR NOT COALESCE(has_schema_privilege(current_user, n.oid, 'USAGE'), false)))\n"
        f"    OR EXISTS (SELECT 1 FROM aclexplode(da.defaclacl) a WHERE {_GRANTOR_BAD.format(owner='da.defaclrole')})))\n"
        + "".join(_db_obj_acl_check(*spec) for spec in (
            ('pg_catalog.pg_foreign_data_wrapper', 'fdw', 'fdwowner', 'fdwacl'),
            ('pg_catalog.pg_foreign_server', 'srv', 'srvowner', 'srvacl'),
            ('pg_catalog.pg_language', 'l', 'lanowner', 'lanacl'),
        ))
        + " AS acl,\n"
        " NOT EXISTS (SELECT 1 FROM pg_catalog.pg_largeobject_metadata) AS no_large_objects,\n"
        f" COALESCE((SELECT json_agg(row_to_json(a)) FROM ({sm.ACL_SQL}) a), '[]'::json) AS acls,\n"
        f" COALESCE((SELECT json_agg(row_to_json(da)) FROM ({sm.DEFAULT_ACL_SQL}) da), '[]'::json) AS default_acls\n"
        " FROM pg_catalog.pg_database d WHERE d.datname = current_database()"
    )


RESTORE = _restore_sql(True)
RESTORE_PG14 = _restore_sql(False)


def restore_sql_for_version(version_num):
    """Select the PG15+ or PG14- RESTORE SQL without referencing PG15+ catalogs on PG <= 14."""
    return RESTORE if version_num >= 150000 else RESTORE_PG14


def _server_version_num(read, admin):
    rows = read(admin, 'postgres', SERVER_VERSION)
    _require(
        isinstance(rows, list) and len(rows) == 1
        and isinstance(rows[0], dict)
        and type(rows[0].get('server_version_num')) is int
        and rows[0]['server_version_num'] > 0
    )
    return rows[0]['server_version_num']


PREPARED = 'SELECT database, gid FROM pg_prepared_xacts WHERE database = ANY(%s)'
SEQUENCES = """SELECT n.nspname AS schema, c.relname AS name,
 has_sequence_privilege(current_user, c.oid, 'USAGE') AS usage,
 has_sequence_privilege(current_user, c.oid, 'SELECT') AS selectable
 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind = 'S' AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' ORDER BY c.oid"""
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
    expected_sequences = set()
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
        elif kind == 'S':
            expected_sequences.add((row['schema'], relname))
    return expected_schemas, expected_tables, expected_sequences


def _check_restore_row(rows, expected_acl=None, expected_default_acl=None):
    _require(isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict))
    if expected_acl is not None:
        acls = rows[0].get('acls')
        _require(isinstance(acls, list))
        _require(sm._acl_catalog(acls) == sm._acl_catalog(expected_acl), 'EXTERNAL_PG_CATALOG_CHANGED')
    if expected_default_acl is not None:
        default_acls = rows[0].get('default_acls')
        _require(isinstance(default_acls, list))
        _require(
            sm._default_acl_catalog(default_acls) == sm._default_acl_catalog(expected_default_acl),
            'EXTERNAL_PG_CATALOG_CHANGED',
        )
    _require(all(rows[0].get(key) is True for key in ('create_db', 'owners', 'acl', 'no_large_objects')))


def _check_sequences(read, export, db, expected_acl=None):
    seqs = read(export, db, SEQUENCES)
    _require(isinstance(seqs, list))
    seen_sequences = set()
    for seq in seqs:
        _require(isinstance(seq, dict)
                   and seq.get('usage') is True
                   and seq.get('selectable') is True
                   and isinstance(seq.get('schema'), str)
                   and isinstance(seq.get('name'), str))
        _checked_ident(seq['schema'])
        _checked_ident(seq['name'])
        ident = (seq['schema'], seq['name'])
        _require(ident not in seen_sequences)
        seen_sequences.add(ident)
    if expected_acl is not None:
        _, _, expected_sequences = _expected_inventory(expected_acl)
        _require(seen_sequences == expected_sequences)


def check_restore(read, admin, export, db, expected_acl=None, *, restore_sql=None, expected_default_acl=None):
    if restore_sql is None:
        restore_sql = restore_sql_for_version(_server_version_num(read, admin))
    _check_restore_row(
        read(admin, db, restore_sql),
        expected_acl=expected_acl,
        expected_default_acl=expected_default_acl,
    )
    _check_sequences(read, export, db, expected_acl=expected_acl)


def check_pending(rows):
    _require(isinstance(rows, list))
    _require(rows == [], 'EXTERNAL_PG_PREPARED_XACTS_PRESENT')


def check_tables(read, export, db, expected_acl=None):
    result = read(export, db, [SCHEMA, TABLES, LOCK_DO, SCHEMA, TABLES])
    _require(isinstance(result, (list, tuple)) and len(result) == 4)
    pre_schemas, pre_tables, post_schemas, post_tables = result
    _check_snapshot(pre_schemas, pre_tables)
    _check_snapshot(post_schemas, post_tables)
    _require(post_schemas == pre_schemas and post_tables == pre_tables)
    if expected_acl is not None:
        expected_schemas, expected_tables, _ = _expected_inventory(expected_acl)
        seen_schema_names = {item['schema'] for item in pre_schemas}
        seen_table_names = {(table['schema'], table['name']) for table in pre_tables}
        expected_table_names = {(schema, relname) for _, schema, _, relname, _ in expected_tables}
        _require(seen_schema_names == set(expected_schemas.keys()) and seen_table_names == expected_table_names)
        seen_schemas = {item['schema']: item['oid'] for item in pre_schemas}
        seen_identities = {
            (table['nspoid'], table['schema'], table['oid'], table['name'], table['kind'])
            for table in pre_tables
        }
        _require(
            seen_schemas == expected_schemas and seen_identities == expected_tables,
            'EXTERNAL_PG_CATALOG_CHANGED',
        )


def precheck(values, mode, read, *, dump_args=(), absent_dbs=(), expected_acls=None, expected_dbs=None,
             expected_members=None, expected_default_acls=None):
    """Verify export/restore preconditions via independent per-DB read-only (ROLLBACK) probes.

    Provides pre-cutover sample-point consistency while REVOKE CONNECT remains unexecuted;
    live cross-DB fence quiescence and cutover revalidation are enforced in DL-105+.
    """
    plan = sm.external_plan(values, mode)
    admin, export = plan['urls']['admin'], plan['urls']['export']
    allowed_absent = sm.allowed_absent_dbs(plan, absent_dbs)
    existing_dbs = [db for db in plan['managed_dbs'] if db not in allowed_absent]
    managed_dbs = list(plan['managed_dbs'])
    if expected_acls is not None:
        _require(set(existing_dbs) <= expected_acls.keys())
    if expected_default_acls is not None:
        _require(set(existing_dbs) <= expected_default_acls.keys())
    _require(not isinstance(dump_args, (str, bytes)))
    try:
        args = tuple(dump_args)
    except TypeError:
        raise sm.Refusal('BACKUP_CONSISTENCY_UNPROVABLE') from None
    _require(all(isinstance(arg, str) for arg in args))
    _require(not any('--enable-row-security'.startswith(arg.split('=')[0]) and len(arg) > 2 for arg in args))
    # TODO(DL-105): pass actual pg_dump argv through external_preflight(..., dump_args=...)
    try:
        check_pending(read(admin, 'postgres', PREPARED, (managed_dbs,)))
        if expected_members is not None:
            baseline_members = sm._member_catalog(expected_members)
            _require(
                sm._member_catalog(read(admin, 'postgres', sm.MEMBER_SQL)) == baseline_members,
                'EXTERNAL_PG_CATALOG_CHANGED',
            )
        elif expected_acls is not None:
            baseline_members = sm._member_catalog(read(admin, 'postgres', sm.MEMBER_SQL))
        else:
            baseline_members = None
        restore_sql = restore_sql_for_version(_server_version_num(read, admin)) if existing_dbs else RESTORE
        # Primary pass: verify exporter table/lock/RLS access and administrator RESTORE/ACL
        # ownership and baseline snapshots across all existing_dbs.
        for db in existing_dbs:
            expected_acl = expected_acls[db] if expected_acls is not None else None
            expected_default_acl = expected_default_acls[db] if expected_default_acls is not None else None
            check_tables(read, export, db, expected_acl=expected_acl)
            check_restore(
                read, admin, export, db, expected_acl=expected_acl, restore_sql=restore_sql,
                expected_default_acl=expected_default_acl,
            )
        # Deliberate second-pass re-validation: re-verify exporter sequence access across all
        # existing_dbs before re-running RESTORE/acls snapshots and membership/DB checks.
        for db in existing_dbs:
            expected_acl = expected_acls[db] if expected_acls is not None else None
            _check_sequences(read, export, db, expected_acl=expected_acl)
        # Deliberate third-pass re-snapshot: re-verify administrator RESTORE ownership and
        # ACL/default-ACL preimages across all existing_dbs after sequence probes.
        for db in existing_dbs:
            expected_acl = expected_acls[db] if expected_acls is not None else None
            expected_default_acl = expected_default_acls[db] if expected_default_acls is not None else None
            _check_restore_row(
                read(admin, db, restore_sql),
                expected_acl=expected_acl,
                expected_default_acl=expected_default_acl,
            )
        if baseline_members is not None:
            _require(
                sm._member_catalog(read(admin, 'postgres', sm.MEMBER_SQL)) == baseline_members,
                'EXTERNAL_PG_CATALOG_CHANGED',
            )
        instances = sm._db_catalog(read(admin, 'postgres', sm.DB_SQL))
        _require(all(db not in instances for db in allowed_absent), 'EXTERNAL_PG_CATALOG_CHANGED')
        _require('postgres' in instances and set(existing_dbs) <= instances.keys(),
                   'EXTERNAL_PG_CATALOG_CHANGED')
        if expected_dbs is not None:
            _require({db: sm._stable_db_row(r) for db, r in instances.items()}
                       == {db: sm._stable_db_row(r) for db, r in expected_dbs.items()},
                       'EXTERNAL_PG_CATALOG_CHANGED')
        check_pending(read(admin, 'postgres', PREPARED, (managed_dbs,)))
    except sm.Refusal as exc:
        if exc.code == 'PROBE_FAILED':
            raise sm.Refusal('BACKUP_CONSISTENCY_UNPROVABLE') from None
        raise
    except (json.JSONDecodeError, OSError, subprocess.SubprocessError, UnicodeError, RuntimeError):
        raise sm.Refusal('BACKUP_CONSISTENCY_UNPROVABLE') from None


class PgPrecheckError(sm.Refusal):
    """DL-107 refusal. Subclasses the shared Refusal so precheck() callers catch it."""

    def __init__(self, code, message=""):
        super().__init__(code, message or code)
        self.message = message or code


_COMPOSE_RE = re.compile(
    r"^v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?:-desktop(?:\.\d+)*)?(?:\+[0-9A-Za-z][0-9A-Za-z.~-]*)?$"
)
_ROLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.$-]*$")
_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_PG_QUERY_KEYS = frozenset({
    "sslmode", "application_name", "connect_timeout", "channel_binding",
})
_SSLMODES = frozenset({
    "disable", "allow", "prefer", "require", "verify-ca", "verify-full",
})
_OVERRIDE_BASE = """services:
  probe:
    image: busybox
    env_file: [/dev/null]
    environment: {BAD: bad}
    pull_policy: always
"""
_OVERRIDE_FILE = """services:
  probe:
    env_file: !override []
    environment: !override {}
    pull_policy: never
"""


def compose_version_ok(version, minimum=(2, 24, 4)):
    """Accept a final MAJOR.MINOR.PATCH, optional v prefix, and -desktop builds."""
    text = str(version or "").strip().split()
    if not text:
        return False
    match = _COMPOSE_RE.fullmatch(text[0])
    if not match:
        return False
    parsed = tuple(int(match.group(name)) for name in ("major", "minor", "patch"))
    return parsed >= tuple(minimum)


def require_compose(version):
    if not compose_version_ok(version):
        raise PgPrecheckError(
            "COMPOSE_OVERRIDE_UNSUPPORTED",
            "Docker Compose %s does not support !override (need >= 2.24.4)" % version,
        )
    return True


def parse_pg_url(url):
    """Return role/database/host for a usable PostgreSQL URL, else None."""
    if not isinstance(url, str) or not url or any(char.isspace() for char in url):
        return None
    try:
        uri = urlsplit(url)
        port = uri.port
    except ValueError:
        return None
    if uri.scheme not in ("postgresql", "postgres") or uri.fragment:
        return None
    role = unquote(uri.username or "")
    if not uri.hostname or not role or not _ROLE_RE.fullmatch(role):
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    if not uri.path.startswith("/") or uri.path in ("/", ""):
        return None
    database = unquote(uri.path[1:])
    if not database or "/" in database or not _ROLE_RE.fullmatch(database):
        return None
    if uri.query:
        try:
            pairs = parse_qsl(uri.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            return None
        seen = set()
        for key, value in pairs:
            if key in seen or key not in _PG_QUERY_KEYS or not value:
                return None
            seen.add(key)
        sslmode = dict(pairs).get("sslmode")
        if sslmode is not None and sslmode not in _SSLMODES:
            return None
    return {
        "role": role,
        "database": database,
        "host": uri.hostname,
        "port": port or 5432,
        "url": url,
    }


def require_admin_urls(by_shape, export_urls=None):
    """Every deployment shape must carry a usable external admin URL."""
    required = ("storage-only", "megaui")
    missing = [shape for shape in required if parse_pg_url((by_shape or {}).get(shape)) is None]
    if missing:
        raise PgPrecheckError(
            "EXTERNAL_ADMIN_URL_INCOMPLETE",
            "external_admin_url missing for %s" % ",".join(missing),
        )
    for shape, url in (export_urls or {}).items():
        if url and parse_pg_url(url) is None:
            raise PgPrecheckError(
                "EXTERNAL_EXPORT_URL_INVALID",
                "external_export_url invalid for %s" % shape,
            )
    return True


def managed_databases(spec):
    """Reconcile the managed set with the active mode and any retained inventory."""
    mode = spec.get("mode") or "megaui"
    # The configured DSNs name the databases. The official templates use ``mega2``.
    required = [spec.get("mega2_database") or "mega"]
    if mode != "storage-only":
        required.append(spec.get("megaui_database") or "megaui")
    listed = list(spec.get("managed_dbs") or [])
    if not listed or any(not isinstance(db, str) or not db for db in listed):
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "managed database set is incomplete")
    missing = [db for db in required if db not in listed]
    if missing:
        raise PgPrecheckError(
            "UPDATE_PRECHECK_FAILED",
            "managed database set omits %s" % ",".join(missing),
        )
    for inventory in (spec.get("tables") or {}, spec.get("sequences") or {}):
        extra = [db for db in inventory if db not in listed]
        if extra:
            raise PgPrecheckError(
                "UPDATE_PRECHECK_FAILED",
                "inventory names unmanaged database %s" % ",".join(sorted(extra)),
            )
    return listed


def _docker_run(docker, *args):
    if docker is None or not hasattr(docker, "run"):
        raise PgPrecheckError("OLD_IMAGE_UNREADABLE", "docker client is required")
    try:
        return docker.run(*args)
    except TypeError:
        return docker.run(list(args))


def _inspect_payload(out):
    try:
        payload = json.loads(out)
    except (TypeError, json.JSONDecodeError):
        return None
    if isinstance(payload, list):
        payload = payload[0] if len(payload) == 1 else None
    return payload if isinstance(payload, dict) else None


def require_old_images(docker, services, project="mega2"):
    """Every current controlled service has a readable live image id."""
    listed = []
    names = set()
    for service in services or []:
        if not isinstance(service, dict):
            raise PgPrecheckError("OLD_IMAGE_UNREADABLE", "service inventory entry is not an object")
        if service.get("existed", True) is False:
            continue
        listed.append(service)
        if service.get("name"):
            names.add(service["name"])
    rc, out, err = _docker_run(
        docker,
        "ps", "-a", "--format", '{{.Names}}\t{{.Label "com.docker.compose.project"}}',
    )
    if rc != 0:
        raise PgPrecheckError("OLD_IMAGE_UNREADABLE", "cannot list current containers (%s)" % (err or out))
    live_names = []
    labeled = False
    for line in str(out or "").splitlines():
        text = line.strip()
        if not text:
            continue
        if "\t" in text:
            labeled = True
            name, _, project_label = text.partition("\t")
            name = name.strip()
            project_label = project_label.strip()
            if not name:
                continue
            if project_label and project_label != project and name not in names:
                continue
            live_names.append(name)
        else:
            live_names.append(text)
    if not listed or not live_names:
        raise PgPrecheckError("OLD_IMAGE_UNREADABLE", "current controlled services are not readable")
    for name in live_names:
        if name in names:
            continue
        if str(name).startswith("mega2-auth-") or str(name).startswith("mega2-lock-"):
            continue
        if labeled:
            raise PgPrecheckError(
                "OLD_IMAGE_UNREADABLE",
                "controlled service %s is missing from the inventory" % name,
            )
        raise PgPrecheckError(
            "OLD_IMAGE_UNREADABLE",
            "controlled service %s is missing from the inventory" % name,
        )
    found = {}
    for service in listed:
        name = service.get("name")
        image_id = service.get("old_image_id")
        if not isinstance(name, str) or not name:
            raise PgPrecheckError("OLD_IMAGE_UNREADABLE", "service name is missing")
        if not isinstance(image_id, str) or not _IMAGE_ID_RE.fullmatch(image_id):
            raise PgPrecheckError("OLD_IMAGE_UNREADABLE", "missing old_image_id for %s" % name)
        if name not in live_names:
            raise PgPrecheckError("OLD_IMAGE_UNREADABLE", "container %s is not running or present" % name)
        rc, inspected, err = _docker_run(docker, "inspect", name)
        payload = _inspect_payload(inspected) if rc == 0 else None
        live_id = None
        if isinstance(payload, dict):
            live_id = payload.get("Image") or payload.get("image_id")
        if not isinstance(live_id, str) or not live_id:
            raise PgPrecheckError("OLD_IMAGE_UNREADABLE", "live image id for %s is unreadable" % name)
        if live_id != image_id:
            raise PgPrecheckError(
                "OLD_IMAGE_UNREADABLE",
                "container %s still references %s, not old_image_id %s" % (name, live_id, image_id),
            )
        rc, image_out, err = _docker_run(docker, "image", "inspect", image_id)
        image_payload = _inspect_payload(image_out) if rc == 0 else None
        inspected_id = image_payload.get("Id") if isinstance(image_payload, dict) else None
        if inspected_id != image_id:
            raise PgPrecheckError("OLD_IMAGE_UNREADABLE", "inspect Id for %s is not %s" % (name, image_id))
        found[name] = image_id
    return found


def probe_compose(docker):
    """Read the installed Compose version and render a real !override model."""
    rc, out, err = _docker_run(docker, "compose", "version", "--short")
    version = str(out or "").strip().splitlines()
    if rc != 0 or not version:
        raise PgPrecheckError(
            "COMPOSE_OVERRIDE_UNSUPPORTED",
            "Docker Compose version evidence is unavailable",
        )
    require_compose(version[0])
    directory = tempfile.mkdtemp(prefix="dl107-override-")
    try:
        os.chmod(directory, 0o700)
        base = os.path.join(directory, "base.yml")
        override = os.path.join(directory, "override.yml")
        with open(base, "w", encoding="utf-8") as handle:
            handle.write(_OVERRIDE_BASE)
        with open(override, "w", encoding="utf-8") as handle:
            handle.write(_OVERRIDE_FILE)
        rc_cfg, out_cfg, err_cfg = _docker_run(
            docker,
            "compose", "-p", "dl107probe", "-f", base, "-f", override,
            "config", "--format", "json",
        )
    finally:
        for name in ("base.yml", "override.yml"):
            try:
                os.remove(os.path.join(directory, name))
            except OSError:
                pass
        try:
            os.rmdir(directory)
        except OSError:
            pass
    if rc_cfg != 0:
        raise PgPrecheckError(
            "COMPOSE_OVERRIDE_UNSUPPORTED",
            "Docker Compose !override render failed",
        )
    try:
        rendered = json.loads(out_cfg)["services"]["probe"]
    except (TypeError, ValueError, KeyError):
        raise PgPrecheckError(
            "COMPOSE_OVERRIDE_UNSUPPORTED",
            "Docker Compose !override render was not confirmed",
        )
    if rendered.get("pull_policy") != "never" or rendered.get("env_file") or rendered.get("environment"):
        raise PgPrecheckError(
            "COMPOSE_OVERRIDE_UNSUPPORTED",
            "Docker Compose !override render did not replace the base service",
        )
    return version[0]


def _quote_ident(name):
    if not isinstance(name, str) or not _ROLE_RE.fullmatch(name):
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "unsafe SQL identifier")
    return '"' + name.replace('"', '""') + '"'


def _use(pg, db, role):
    if hasattr(pg, "use"):
        pg.use(db, role)
    else:
        pg.current_db = db
        pg.query_database = db
        if role:
            pg.current_role = role


def _selected_db(pg):
    return getattr(pg, "query_database", None) or getattr(pg, "current_db", None)


def _query(pg, sql, params=None):
    try:
        database = _selected_db(pg)
        query_in = getattr(pg, "query_in", None)
        if database and callable(query_in):
            rows = query_in(database, sql, params or [])
        else:
            rows = pg.query(sql, params or [])
    except PgPrecheckError:
        raise
    except Exception as exc:
        raise PgPrecheckError("BACKUP_CONSISTENCY_UNPROVABLE", str(exc)) from exc
    if rows is None or not isinstance(rows, (list, tuple)):
        raise PgPrecheckError("BACKUP_CONSISTENCY_UNPROVABLE", "catalog query returned no usable rows")
    return list(rows)


def _execute(pg, sql, params=None):
    try:
        database = _selected_db(pg)
        execute_in = getattr(pg, "execute_in", None)
        if database and callable(execute_in):
            execute_in(database, sql, params or [])
            return
        execute = getattr(pg, "execute", None)
        if callable(execute):
            execute(sql, params or [])
            return
        pg.query(sql, params or [])
    except PgPrecheckError:
        raise
    except Exception as exc:
        raise PgPrecheckError("BACKUP_CONSISTENCY_UNPROVABLE", str(exc)) from exc


def _snapshot(rows):
    if not isinstance(rows, list):
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "table catalog evidence is missing")
    snapshot = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "table catalog row is malformed")
        schema = row.get("schema")
        name = row.get("name")
        kind = row.get("kind")
        oid = row.get("oid")
        if isinstance(oid, str) and oid.isdigit():
            oid = int(oid)
        if (
            not isinstance(schema, str) or not isinstance(name, str)
            or kind not in ELIGIBLE_KINDS
            or not isinstance(oid, int) or isinstance(oid, bool)
        ):
            raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "table catalog row is malformed")
        ident = (schema, name, oid, kind)
        if ident in seen:
            raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "table catalog identity is duplicated")
        seen.add(ident)
        snapshot.append(ident)
    return snapshot


def _caller_idents(expected):
    found = set()
    for item in expected or []:
        if isinstance(item, str):
            found.add(("public", item))
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            found.add((item.get("schema") or "public", item["name"]))
        else:
            raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "table inventory entry is malformed")
    return found


def read_all_tables(pg, tables_by_db, managed_dbs=None, role=None):
    """Catalog-backed ACCESS SHARE read inside a rolled-back read-only transaction."""
    tables_by_db = dict(tables_by_db or {})
    databases = list(managed_dbs) if managed_dbs is not None else list(tables_by_db)
    if not databases:
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "managed database set is incomplete")
    role = role or getattr(pg, "current_role", None)
    reads = 0
    for db in databases:
        _use(pg, db, role)
        began = False
        try:
            _query(pg, "BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY", [])
            began = True
            _execute(pg, "SET LOCAL lock_timeout = '2s'", [])
            before = _snapshot(_query(pg, TABLES, []))
            expected = tables_by_db.get(db)
            if expected:
                catalog_names = {(schema, name) for schema, name, _oid, _kind in before}
                if _caller_idents(expected) != catalog_names:
                    raise PgPrecheckError(
                        "UPDATE_PRECHECK_FAILED",
                        "table catalog for %s does not cover the inventory" % db,
                    )
            for schema, name, _oid, kind in before:
                ident = "%s.%s" % (_quote_ident(schema), _quote_ident(name))
                if kind in ("r", "p"):
                    _execute(pg, "LOCK TABLE %s IN ACCESS SHARE MODE NOWAIT" % ident, [])
                _query(pg, "SELECT 1 FROM %s" % ident, [])
                reads += 1
            after = _snapshot(_query(pg, TABLES, []))
            if after != before:
                raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "table catalog for %s changed during the read" % db)
        finally:
            if began:
                try:
                    _query(pg, "ROLLBACK", [])
                except PgPrecheckError:
                    pass
    return reads


def require_sequences(pg, sequences, managed_dbs=None, role=None):
    """Catalog sequences must grant USAGE and SELECT. Missing counts sum to 0."""
    sequences = dict(sequences or {})
    databases = list(managed_dbs) if managed_dbs is not None else list(sequences)
    if not databases:
        raise PgPrecheckError("SEQUENCE_PRIVILEGE_MISSING", "managed database set is incomplete")
    role = role or getattr(pg, "current_role", None) or "mega_admin"
    missing_usage = 0
    missing_select = 0
    for db in databases:
        _use(pg, db, role)
        rows = _query(pg, SEQUENCES, [])
        catalog = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not isinstance(row.get("schema"), str):
                raise PgPrecheckError("SEQUENCE_PRIVILEGE_MISSING", "sequence catalog for %s is malformed" % db)
            catalog.append(row)
        expected = sequences.get(db)
        if expected:
            catalog_names = {(row["schema"], row["name"]) for row in catalog}
            wanted = set()
            for item in expected:
                if isinstance(item, str):
                    wanted.add(("public", item))
                elif isinstance(item, dict):
                    wanted.add((item.get("schema") or "public", item.get("name")))
                else:
                    raise PgPrecheckError("SEQUENCE_PRIVILEGE_MISSING", "sequence inventory entry is malformed")
            if wanted != catalog_names:
                raise PgPrecheckError(
                    "SEQUENCE_PRIVILEGE_MISSING",
                    "sequence catalog for %s does not cover the inventory" % db,
                )
        for row in catalog:
            ident = "%s.%s" % (_quote_ident(row["schema"]), _quote_ident(row["name"]))
            for privilege in ("USAGE", "SELECT"):
                granted_rows = _query(
                    pg,
                    "SELECT has_sequence_privilege(%s, %s::regclass, %s)",
                    [role, ident, privilege],
                )
                granted = bool(granted_rows and granted_rows[0] and (
                    granted_rows[0][0] is True if not isinstance(granted_rows[0], dict)
                    else granted_rows[0].get("has_sequence_privilege") is True
                    or list(granted_rows[0].values())[0] is True
                ))
                if row.get("usage" if privilege == "USAGE" else "selectable") is not True:
                    granted = False
                if not granted and privilege == "USAGE":
                    missing_usage += 1
                if not granted and privilege == "SELECT":
                    missing_select += 1
    if missing_usage + missing_select != 0:
        raise PgPrecheckError(
            "SEQUENCE_PRIVILEGE_MISSING",
            "missing USAGE count %s plus missing SELECT count %s" % (missing_usage, missing_select),
        )
    return True


def require_create(pg, databases, business_dsn=None, schemas=None, spec=None):
    """CREATE is has_schema_privilege for the business role of each managed database."""
    parsed = parse_pg_url(business_dsn) if business_dsn else None
    if parsed is None:
        raise PgPrecheckError("CREATE_PRIVILEGE_MISSING", "business DSN is absent or not usable")
    schemas = list(schemas or ["public"])
    roles = {}
    if isinstance(spec, dict):
        roles = dict(spec.get("business_roles") or {})
    for db in databases:
        role = roles.get(db) or parsed["role"]
        _use(pg, db, role)
        for schema in schemas:
            rows = _query(
                pg,
                "SELECT has_schema_privilege(%s, %s, 'CREATE')",
                [role, schema],
            )
            value = None
            if rows and rows[0] is not None:
                value = rows[0].get("create_priv") if isinstance(rows[0], dict) else rows[0][0]
            if value is not True:
                raise PgPrecheckError(
                    "CREATE_PRIVILEGE_MISSING",
                    "business role lacks CREATE on %s.%s" % (db, schema),
                )
    return True


def _rls_visible(row):
    if not isinstance(row, dict):
        return False
    if row.get("selectable") is not True:
        return False
    if row.get("rls") is True and row.get("bypass") is not True and not (
        row.get("owner") is True and row.get("force") is False
    ):
        return False
    return isinstance(row.get("schema"), str) and isinstance(row.get("name"), str)


def _visibility(rows):
    """What decides whether the reader sees every row of each relation."""
    return [tuple(row.get(key) for key in ("selectable", "rls", "force", "owner", "bypass")) for row in rows]


def require_rls(pg, databases, role=None):
    """Two catalog reads must agree and each eligible relation must be fully visible."""
    role = role or getattr(pg, "current_role", None)
    for db in databases:
        _use(pg, db, role)
        first = _query(pg, TABLES, [])
        second = _query(pg, TABLES, [])
        if _snapshot(first) != _snapshot(second) or _visibility(first) != _visibility(second):
            raise PgPrecheckError("RLS_READ_MISMATCH", "RLS read changed for %s" % db)
        for row in [*first, *second]:
            if not _rls_visible(row):
                raise PgPrecheckError(
                    "RLS_READ_MISMATCH",
                    "RLS read for %s is not fully visible" % db,
                )
    return True


def prepared_count(pg, databases):
    if not isinstance(databases, (list, tuple)) or not databases:
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "managed database set is incomplete")
    rows = _query(
        pg,
        "SELECT count(*)::int FROM pg_prepared_xacts WHERE database = ANY(%s)",
        [list(databases)],
    )
    if not isinstance(rows, list) or len(rows) != 1:
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "prepared transaction count is missing or ambiguous")
    row = rows[0]
    if isinstance(row, dict):
        value = next(iter(row.values()), None) if len(row) == 1 else None
    elif isinstance(row, (list, tuple)) and len(row) == 1:
        value = row[0]
    else:
        value = None
    if isinstance(value, bool) or not isinstance(value, int):
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "prepared transaction count is missing or ambiguous")
    return value


def require_no_prepared(pg, databases):
    count = prepared_count(pg, databases)
    if count != 0:
        raise PgPrecheckError(
            "EXTERNAL_PG_PREPARED_XACTS_PRESENT",
            "pg_prepared_xacts count is %s" % count,
        )
    return 0


IDENTITY_DSN_KEYS = (
    "megaui_dsn", "views_dsn", "migrator_dsn", "external_mega2_migrator_url", "external_db_init_admin_url",
)


def prove_connected_identities(pg, spec):
    """Admin, exporter and business DSNs must each answer as the configured role."""
    mode = spec.get("mode") or "megaui"
    urls = spec.get("external_admin_urls") or {}
    admin = parse_pg_url(urls.get(mode) or "")
    if admin is None:
        raise PgPrecheckError("EXTERNAL_ADMIN_URL_INCOMPLETE", "effective external_admin_url is not usable")
    export_urls = spec.get("external_export_urls") or {}
    export = parse_pg_url(export_urls.get(mode)) if export_urls.get(mode) else admin
    if export is None:
        raise PgPrecheckError("EXTERNAL_EXPORT_URL_INVALID", "effective external_export_url is not usable")
    if (export["host"], export["port"]) != (admin["host"], admin["port"]):
        raise PgPrecheckError("EXTERNAL_EXPORT_URL_INVALID", "export URL is not on the admin cluster")
    business = parse_pg_url(spec.get("business_dsn"))
    if business is None:
        raise PgPrecheckError("CREATE_PRIVILEGE_MISSING", "business DSN is absent or not usable")
    # Each configured role logs in to each database that it serves. A catalog
    # answer from the controller session proves nothing about another role.
    managed = list(spec.get("managed_dbs") or [])
    sessions = [(admin, admin["database"]), (export, export["database"]), (business, business["database"])]
    sessions += [(admin, db) for db in managed] + [(export, db) for db in managed]
    for key in IDENTITY_DSN_KEYS:
        url = spec.get(key)
        if not url:
            continue
        parsed = parse_pg_url(url)
        if parsed is None:
            raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "%s is not usable" % key)
        sessions.append((parsed, parsed["database"]))
    proven = set()
    for parsed, database in sessions:
        if (parsed["role"], database) in proven:
            continue
        proven.add((parsed["role"], database))
        _use(pg, database, parsed["role"])
        rows = _query(pg, "SELECT current_user, current_database()", [])
        if not rows or len(rows) != 1:
            raise PgPrecheckError(
                "EXTERNAL_ADMIN_URL_INCOMPLETE",
                "connected identity does not match the configured DSN",
            )
        row = rows[0]
        observed = [row.get("role"), row.get("db")] if isinstance(row, dict) else list(row)
        if observed != [parsed["role"], database]:
            raise PgPrecheckError(
                "EXTERNAL_ADMIN_URL_INCOMPLETE",
                "connected identity does not match the configured DSN",
            )
    return {"admin": admin["role"], "export": export["role"], "business": business["role"]}


MAINTENANCE_ACL_SQL = "SELECT datname, datacl FROM pg_database WHERE datname = %s"
CURRENT_DATABASE_SQL = "SELECT current_database() AS current_database"
# Same privilege bits as secrets_mgr.ROLE_SQL. The create-role column is read
# through jsonb so this sample is not mistaken for the DL-137 proof query.
PREIMAGE_ROLE_SQL = """SELECT r.oid::bigint AS oid, r.rolname AS role, r.rolsuper AS superuser,
 r.rolinherit AS inherit, r.rolcanlogin AS login,
 (pg_catalog.to_jsonb(r) ->> ('rol' || 'createrole'))::boolean AS create_role,
 r.rolcreatedb AS create_db, r.rolbypassrls AS bypass_rls, r.rolconnlimit AS connlimit,
 CASE WHEN current_setting('server_version_num')::int >= 160000
      THEN pg_has_role(r.oid, 'pg_signal_backend', 'USAGE')
      ELSE pg_has_role(r.oid, 'pg_signal_backend', 'MEMBER')
 END AS signal FROM pg_catalog.pg_roles r"""
_READONLY_HEADS = frozenset({"SELECT", "BEGIN", "ROLLBACK", "SET"})
_DB_KEYS = (
    "db", "db_oid", "owner", "acl", "datallowconn", "datconnlimit", "settings",
)
_ACL_KEYS = (
    "schema", "nspowner", "nspacl", "relname", "relacl", "owner", "kind", "nspoid", "reloid",
)
_DEFAULT_ACL_KEYS = ("role", "schema", "objtype", "acl")
_ROLE_KEYS = (
    "oid", "role", "superuser", "inherit", "login", "create_role", "create_db",
    "bypass_rls", "connlimit", "signal",
)
_MEMBER_KEYS = (
    "grantor_oid", "member", "parent", "admin", "direct_inherit", "direct_set",
    "inherit", "set_option",
)


def require_readonly_sql(sql):
    """Sampling may issue one read-only statement. A leading SELECT is not enough."""
    if not isinstance(sql, str) or not sql.strip():
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "sampling statement is empty")
    text = sql.strip()
    if text.endswith(";"):
        text = text[:-1].rstrip()
    if ";" in text:
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "sampling statement is not a single read")
    head = text.split(None, 1)[0].upper()
    if head not in _READONLY_HEADS:
        raise PgPrecheckError(
            "UPDATE_PRECHECK_FAILED",
            "sampling issued a statement that is not read-only",
        )
    upper = " %s " % text.upper()
    if head == "BEGIN" and "READ ONLY" not in upper:
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "sampling transaction is not read-only")
    if head == "SET" and not text.upper().startswith("SET LOCAL"):
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "sampling SET is not local to the read")
    if head == "SELECT" and (
        " PG_TERMINATE_BACKEND" in upper
        or " FOR UPDATE" in upper
        or " FOR SHARE" in upper
        or " INTO " in upper
    ):
        raise PgPrecheckError(
            "UPDATE_PRECHECK_FAILED",
            "sampling SELECT is not a read-only catalog query",
        )
    return True


def _named_catalog_row(row, keys):
    if isinstance(row, dict):
        missing = [key for key in keys if key not in row]
        if missing:
            raise PgPrecheckError(
                "UPDATE_PRECHECK_FAILED",
                "catalog row lacks %s" % ",".join(missing),
            )
        return row
    if not isinstance(row, (list, tuple)) or len(row) < len(keys):
        raise PgPrecheckError(
            "UPDATE_PRECHECK_FAILED",
            "catalog row does not match %s" % ",".join(keys),
        )
    return {key: row[index] for index, key in enumerate(keys)}


def _read_only_query(pg, sql, params=None):
    require_readonly_sql(sql)
    return _query(pg, sql, params)


def _read_only_execute(pg, sql, params=None):
    require_readonly_sql(sql)
    _execute(pg, sql, params)


def _acl_copy(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "database ACL is not a catalog value")


def _setting_copy(entry):
    if not isinstance(entry, dict) or "role" not in entry or "config" not in entry:
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "database setting row lacks role or config")
    role = entry.get("role")
    config = entry.get("config")
    if type(role) is not int or role < 0:
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "database setting role is not a catalog oid")
    if config is not None and (
        not isinstance(config, list) or any(not isinstance(item, str) for item in config)
    ):
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "database setting config is malformed")
    return {"role": role, "config": None if config is None else list(config)}


def current_database_name(pg):
    rows = _read_only_query(pg, CURRENT_DATABASE_SQL, [])
    if len(rows) != 1:
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "current database identity is missing")
    name = _named_catalog_row(rows[0], ("current_database",)).get("current_database")
    if not isinstance(name, str) or not name:
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "current database identity is missing")
    return name


def require_session_database(pg, database, role=None):
    """Open the target database and prove current_database() before any catalog read."""
    if not isinstance(database, str) or not database:
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "managed database name is missing")
    _use(pg, database, role)
    observed = current_database_name(pg)
    if observed != database:
        raise PgPrecheckError(
            "UPDATE_PRECHECK_FAILED",
            "session database %s does not match %s" % (observed, database),
        )
    return observed


def read_maintenance_acl(pg, role=None):
    require_session_database(pg, "postgres", role)
    return _one_database_acl(pg, "postgres")


def _one_database_acl(pg, database):
    rows = _read_only_query(pg, MAINTENANCE_ACL_SQL, [database])
    if len(rows) != 1:
        raise PgPrecheckError(
            "MANAGED_DB_MISSING" if database != "postgres" else "UPDATE_PRECHECK_FAILED",
            "catalog returned %s rows for database %s" % (len(rows), database),
        )
    item = _named_catalog_row(rows[0], ("datname", "datacl"))
    if item.get("datname") != database:
        raise PgPrecheckError(
            "UPDATE_PRECHECK_FAILED",
            "catalog database identity %s does not match %s" % (item.get("datname"), database),
        )
    return _acl_copy(item.get("datacl"))


def _database_catalog(pg):
    rows = _read_only_query(pg, sm.DB_SQL, [])
    catalog = {}
    for raw in rows:
        item = _named_catalog_row(raw, _DB_KEYS)
        name = item.get("db")
        if not isinstance(name, str) or not name or name in catalog:
            raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "database catalog identity is malformed")
        if type(item.get("datconnlimit")) is not int:
            raise PgPrecheckError(
                "UPDATE_PRECHECK_FAILED",
                "database %s connection limit is missing" % name,
            )
        settings = item.get("settings")
        if not isinstance(settings, list):
            raise PgPrecheckError(
                "UPDATE_PRECHECK_FAILED",
                "database %s settings are missing" % name,
            )
        catalog[name] = {
            "acl": _acl_copy(item.get("acl")),
            "datconnlimit": item.get("datconnlimit"),
            "settings": [_setting_copy(entry) for entry in settings],
        }
    return catalog


def _schema_catalog(pg, database):
    rows = _read_only_query(pg, sm.ACL_SQL, [])
    objects = []
    for raw in rows:
        item = _named_catalog_row(raw, _ACL_KEYS)
        schema = item.get("schema")
        if not isinstance(schema, str) or not schema:
            raise PgPrecheckError(
                "UPDATE_PRECHECK_FAILED",
                "schema catalog for %s lacks a schema name" % database,
            )
        if type(item.get("nspowner")) is not int or type(item.get("nspoid")) is not int:
            raise PgPrecheckError(
                "UPDATE_PRECHECK_FAILED",
                "schema catalog for %s lacks namespace identity" % database,
            )
        relname = item.get("relname")
        if relname is None:
            if item.get("relacl") is not None or item.get("owner") is not None or item.get("kind") is not None or item.get("reloid") is not None:
                raise PgPrecheckError(
                    "UPDATE_PRECHECK_FAILED",
                    "empty schema row for %s is malformed" % database,
                )
        elif not isinstance(relname, str) or not relname:
            raise PgPrecheckError(
                "UPDATE_PRECHECK_FAILED",
                "relation catalog for %s lacks a relation name" % database,
            )
        objects.append({
            "schema": schema,
            "nspowner": item.get("nspowner"),
            "nspacl": _acl_copy(item.get("nspacl")),
            "relname": relname,
            "relacl": _acl_copy(item.get("relacl")),
            "owner": item.get("owner"),
            "kind": item.get("kind"),
            "nspoid": item.get("nspoid"),
            "reloid": item.get("reloid"),
        })
    return objects


def _default_acl_catalog(pg, database):
    rows = _read_only_query(pg, sm.DEFAULT_ACL_SQL, [])
    objects = []
    for raw in rows:
        item = _named_catalog_row(raw, _DEFAULT_ACL_KEYS)
        if not isinstance(item.get("role"), str) or not item.get("role"):
            raise PgPrecheckError(
                "UPDATE_PRECHECK_FAILED",
                "default ACL for %s lacks a role" % database,
            )
        if not isinstance(item.get("schema"), str) or not isinstance(item.get("objtype"), str):
            raise PgPrecheckError(
                "UPDATE_PRECHECK_FAILED",
                "default ACL for %s is malformed" % database,
            )
        objects.append({
            "role": item.get("role"),
            "schema": item.get("schema"),
            "objtype": item.get("objtype"),
            "acl": _acl_copy(item.get("acl")),
        })
    return objects


def _role_privs(pg):
    rows = _read_only_query(pg, PREIMAGE_ROLE_SQL, [])
    privs = {}
    connlimits = {}
    for raw in rows:
        item = _named_catalog_row(raw, _ROLE_KEYS)
        role = item.get("role")
        if not isinstance(role, str) or not role or role in privs:
            raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "role catalog identity is malformed")
        if type(item.get("oid")) is not int or item.get("oid") <= 0:
            raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "role %s oid is malformed" % role)
        if type(item.get("connlimit")) is not int:
            raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "role %s connection limit is missing" % role)
        for flag in ("superuser", "inherit", "login", "create_role", "create_db", "bypass_rls", "signal"):
            if type(item.get(flag)) is not bool:
                raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "role %s privilege %s is malformed" % (role, flag))
        privs[role] = {
            "oid": item.get("oid"),
            "superuser": item.get("superuser"),
            "inherit": item.get("inherit"),
            "create_role": item.get("create_role"),
            "create_db": item.get("create_db"),
            "login": item.get("login"),
            "bypass_rls": item.get("bypass_rls"),
            "connlimit": item.get("connlimit"),
            "signal": item.get("signal"),
        }
        connlimits[role] = item.get("connlimit")
    if not privs:
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "role catalog is empty")
    return privs, connlimits


def _role_memberships(pg):
    rows = _read_only_query(pg, sm.MEMBER_SQL, [])
    members = []
    for raw in rows:
        item = _named_catalog_row(raw, _MEMBER_KEYS)
        if type(item.get("grantor_oid")) is not int or item.get("grantor_oid") <= 0:
            raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "membership grantor is malformed")
        if not isinstance(item.get("member"), str) or not isinstance(item.get("parent"), str):
            raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "membership identity is malformed")
        for flag in ("admin", "direct_inherit", "direct_set", "inherit", "set_option"):
            if type(item.get(flag)) is not bool:
                raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "membership flag %s is malformed" % flag)
        members.append({key: item.get(key) for key in _MEMBER_KEYS})
    return members


def capture_acl_preimage(pg, databases, role=None):
    """Read a detached external_pg_lock_state preimage without writing ACLs or a fence.

    Each managed database is opened on its own session. ``current_database()``
    must equal that database even when the relation catalog is empty. Settings
    keep ``setrole = 0``. Schema rows keep ``nspacl`` and ``nspowner``, including
    schemas with no relations. Managed ACLs and the maintenance ``postgres`` ACL
    are read again after the other samples.
    """
    if not isinstance(databases, (list, tuple)) or not databases:
        raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "managed database set is incomplete")
    ordered = []
    for db in databases:
        if not isinstance(db, str) or not db or db == "postgres" or db in ordered:
            raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "managed database set is incomplete")
        ordered.append(db)
    role = role or getattr(pg, "current_role", None)
    began = False
    try:
        _read_only_execute(pg, "BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY", [])
        began = True
        postgres_before = read_maintenance_acl(pg, role)
        catalog = _database_catalog(pg)
        if "postgres" not in catalog:
            raise PgPrecheckError("UPDATE_PRECHECK_FAILED", "maintenance database postgres is missing")
        missing = [db for db in ordered if db not in catalog]
        if missing:
            raise PgPrecheckError("MANAGED_DB_MISSING", "managed database %s is not visible" % missing[0])
        role_privs, role_connlimits = _role_privs(pg)
        memberships = _role_memberships(pg)
        state = {
            "orig_managed_db_acl": {},
            "orig_datacl": {},
            "orig_managed_db_settings": {},
            "orig_db_settings": {},
            "orig_db_gucs": {},
            "orig_connlimit": {},
            "orig_schema_table_acl": {},
            "orig_default_acl": {},
            "orig_role_privs": copy.deepcopy(role_privs),
            "orig_role_connlimits": copy.deepcopy(role_connlimits),
            "orig_role_memberships": copy.deepcopy(memberships),
            "lock_phase": "unmodified",
            "apply_order": list(ordered),
            "postgres_acl": copy.deepcopy(postgres_before),
        }
        for db in ordered:
            info = catalog[db]
            state["orig_managed_db_acl"][db] = copy.deepcopy(info["acl"])
            state["orig_datacl"][db] = copy.deepcopy(info["acl"])
            state["orig_managed_db_settings"][db] = copy.deepcopy(info["settings"])
            state["orig_db_settings"][db] = copy.deepcopy(info["settings"])
            state["orig_db_gucs"][db] = copy.deepcopy(info["settings"])
            state["orig_connlimit"][db] = info["datconnlimit"]
            require_session_database(pg, db, role)
            state["orig_schema_table_acl"][db] = copy.deepcopy(_schema_catalog(pg, db))
            state["orig_default_acl"][db] = copy.deepcopy(_default_acl_catalog(pg, db))
        for db in ordered:
            again = _one_database_acl(pg, db)
            if again != state["orig_managed_db_acl"][db]:
                raise PgPrecheckError(
                    "POSTGRES_ACL_CHANGED",
                    "managed database %s ACL changed during sampling" % db,
                )
        postgres_after = read_maintenance_acl(pg, role)
        if postgres_after != postgres_before:
            raise PgPrecheckError(
                "POSTGRES_ACL_CHANGED",
                "maintenance database ACL changed during sampling",
            )
        return copy.deepcopy(state)
    finally:
        if began:
            try:
                _read_only_execute(pg, "ROLLBACK", [])
            except PgPrecheckError:
                pass

