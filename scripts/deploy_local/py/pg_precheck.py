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
