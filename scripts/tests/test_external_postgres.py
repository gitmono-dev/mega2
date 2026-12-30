import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.test_deploy_local_upgrade import template_init_command, upgrade_jobs
STAGE = Path(__file__).resolve().parents[2]
# Sourced wizard fixtures use a pure run_py command to unpack the verified
# bundle before the manifest precheck, including the timed FIFO probes.
SCRIPT = STAGE / 'deploy-local.sh'
WIZARD_BOOTSTRAP = f'source "{SCRIPT}"; run_py normalize-size 1G >/dev/null'
SECRETS_MGR_PY = STAGE / 'scripts' / 'deploy_local' / 'py' / 'secrets_mgr.py'
from deploy_local.py import app, compose_gen, config_loader, options_schema, secrets_mgr as sm


def url(user, db, extra=''):
    suffix = f'&{extra}' if extra else ''
    return f'postgresql://{user}:p%25%40%24@pg.invalid/{db}?sslmode=require&application_name=a%20b{suffix}'


def config(extra=''):
    return {'database.external_' + name + '_url': url(user, db, extra) for name, user, db in (
        ('mega2', 'app', 'a'), ('admin', 'control', 'postgres'), ('export', 'reader', 'postgres'),
        ('views', 'viewer', 'views'), ('megaui', 'web', 'web'), ('migrator', 'migrate', 'web'),
        ('mega2_migrator', 'engine', 'a'), ('db_init_admin', 'init', 'postgres'))}


def legacy_website_db_init_node_wrapper():
    # Older image templates used the embedded Node wrapper. The stock template
    # test below verifies the current locked migrator as well.
    return '\n'.join(compose_gen._WEBSITE_DB_INIT_STOCK_LINES)


def _storage_cwd(tmp, model='storage.json'):
    """Keep implicit source discovery in dry runs using the fixture's own model."""
    name = 'linux-storage-only-compose.yml'
    cwd = tmp / 'stock'
    cwd.mkdir(exist_ok=True)
    if model is None:
        source = json.dumps({'services': {
            name: {'image': image} for name, image in (
                ('postgres', 'postgres:18'), ('redis', 'redis:8'),
                ('rustfs', 'rustfs:1'), ('rustfs-init', 'rustfs:1'), ('mega2', 'mega2:1'),
            )
        }})
    else:
        source = (tmp / model).read_text(encoding='utf-8')
    (cwd / name).write_text(source, encoding='utf-8')
    return cwd


def _credential_snapshot(root):
    """Include nested OTP files and empty directories in rollback checks."""
    entries = {}
    for path in root.rglob('*'):
        if path == root / 'install.lock':
            continue
        key = path.relative_to(root)
        if path.is_symlink():
            entries[key] = ('link', os.readlink(path))
        else:
            entries[key] = None if path.is_dir() else path.read_bytes()
    return entries


def write_secret(path, text):
    path.write_text(text + '\n', encoding='utf-8')
    path.chmod(0o600)
    return path


def _probe_sql(sql, params=()):
    return isinstance(sql, str) and (sql == 'SELECT current_database()' or 'datname = ANY' in sql)


class _Dl27Catalog:
    """Minimal catalog answers so DL-27 verify_external stubs can reach role_precheck."""

    def __init__(self, extra_controls=(), include_engine_on_megaui=True):
        self.users = set()
        self.dbs = set()
        self.web_absent = False
        self.extra_controls = set(extra_controls)
        self.include_engine_on_megaui = include_engine_on_megaui

    def observe(self, dsn, db, failed=False):
        user = urlsplit(dsn).username
        if user:
            self.users.add(unquote(user))
        self.dbs.add(db)
        if db == 'web' and failed:
            self.web_absent = True
        elif db == 'web' and not failed:
            self.web_absent = False

    def _shape(self):
        megaui = bool(self.users & {'web', 'migrate', 'init'} or 'web' in self.dbs)
        managed = {'app'}
        dbs = ['a']
        controls = {'control'} | self.extra_controls
        if 'reader' in self.users:
            controls.add('reader')
        if 'viewer' in self.users or 'views' in self.dbs:
            managed.add('viewer')
            dbs.append('views')
        if megaui:
            managed.add('web')
            dbs.append('web')
            if 'init' in self.users or 'migrate' in self.users:
                controls.update(('migrate', 'init') + (('engine',) if self.include_engine_on_megaui else ()))
        return managed, controls, dbs

    def rows(self, dsn, db, sql):
        if isinstance(sql, (list, tuple)):
            schemas = [{'oid': 2200, 'schema': 'public', 'allowed': True}]
            return [schemas, [], schemas, []]
        managed, controls, managed_dbs = self._shape()
        roles = managed | controls
        universe = sorted(roles | {'control', 'reader', 'viewer', 'web', 'migrate', 'engine', 'init', 'app'})
        role_oids = {role: 16385 + idx for idx, role in enumerate(universe)}
        if 'AS server_version_num' in sql:
            return [{'server_version_num': 160000}]
        if 'pg_prepared_xacts' in sql:
            return []
        if 'has_database_privilege' in sql and 'AS create_db' in sql:
            return [{'create_db': True, 'owners': True, 'acl': True, 'no_large_objects': True,
                     'acls': [{'schema': 'public', 'nspowner': role_oids['control'],
                               'nspacl': None, 'relname': None, 'relacl': None, 'owner': None,
                               'kind': None, 'nspoid': 2200, 'reloid': None}],
                     'default_acls': self.rows(dsn, db, 'pg_default_acl')}]
        if 'has_sequence_privilege' in sql:
            return []
        if 'has_usage' in sql and 'has_create' in sql:
            oid_to_role = {v: k for k, v in role_oids.items()}
            in_part = sql.split('r.oid IN (', 1)[1].split(')', 1)[0]
            return [{'role': oid_to_role[int(tok.strip())], 'has_usage': True, 'has_create': True}
                    for tok in in_part.split(',') if tok.strip()]
        if 'has_schema_privilege' in sql or 'has_database_privilege' in sql:
            return [{'allowed': True}]
        if 'pg_default_acl' in sql:
            if db == 'web':
                return [{'role': r, 'schema': 'public', 'objtype': objt, 'acl': [f'web={bits}/{r}']}
                        for r in sorted(controls) for objt, bits in (('r', 'arwd'), ('S', 'rU'))]
            return []
        if 'pg_namespace' in sql:
            return [{'schema': 'public', 'nspowner': role_oids['control'],
                     'nspacl': None, 'relname': None, 'relacl': None, 'owner': None,
                     'kind': None, 'nspoid': 2200, 'reloid': None}]
        if 'pg_auth_members' in sql:
            rows = [{'grantor_oid': role_oids['control'], 'member': 'control', 'parent': role,
                     'admin': True, 'direct_inherit': False, 'direct_set': False,
                     'inherit': False, 'set_option': False}
                    for role in sorted(managed)]
            rows.append({'grantor_oid': role_oids['control'], 'member': 'init', 'parent': 'control',
                         'admin': False, 'direct_inherit': False, 'direct_set': True,
                         'inherit': False, 'set_option': True})
            return rows
        if 'pg_roles' in sql:
            return [{'oid': role_oids[role], 'role': role, 'superuser': False, 'inherit': True, 'login': True,
                     'create_role': role == 'control', 'create_db': True, 'bypass_rls': False,
                     'connlimit': 4 if role in ('migrate', 'engine') else -1, 'signal': role == 'control'}
                    for role in universe]
        if 'pg_database' in sql and 'datacl' in sql:
            direct_oids = [role_oids[r] for r in sorted(managed | controls)]
            rows = [{'db': 'postgres', 'db_oid': 1, 'owner': 'control', 'acl': None, 'settings': [],
                     'datallowconn': True, 'datconnlimit': -1, 'public_connect': False, 'direct_oids': [],
                     'grantee_oids': [], 'active': [], 'dependencies': []}]
            for idx, name in enumerate(managed_dbs, start=1):
                if name == 'web' and self.web_absent:
                    continue
                rows.append({'db': name, 'db_oid': 16400 + idx, 'owner': 'control', 'acl': ['snapshot'], 'settings': [],
                             'datallowconn': True, 'datconnlimit': -1, 'public_connect': False,
                             'direct_oids': direct_oids, 'grantee_oids': direct_oids,
                             'active': [], 'dependencies': []})
            return rows
        raise AssertionError(sql)


def _quiet_psql_catalog(cat, payload, env):
    user = (env or {}).get('PGUSER', '')
    db = (env or {}).get('PGDATABASE', 'postgres')
    sql = payload or ''
    dsn = f'postgresql://{user}@pg/{db}'
    if 'LOCK TABLE' in sql and 'DO $dl$' in sql:
        return '[{"oid":2200,"schema":"public","allowed":true}]\n[]\n[{"oid":2200,"schema":"public","allowed":true}]\n[]\n'
    if 'AS server_version_num' in sql:
        return '[{"server_version_num":160000}]\n'
    if 'pg_prepared_xacts' in sql:
        return '[]\n'
    if 'has_database_privilege' in sql and 'AS create_db' in sql:
        cat.observe(dsn, db)
        return json.dumps(cat.rows(dsn, db, sql)) + '\n'
    if 'has_sequence_privilege' in sql:
        return '[]\n'
    if '__dl85_batch__' in sql:
        cat.observe(dsn, db)
        doc = {}
        for key, q in (('roles', 'pg_roles'), ('members', 'pg_auth_members'),
                       ('dbs', 'pg_database'), ('acl', 'pg_namespace'),
                       ('default_acl', 'pg_default_acl')):
            if q in sql:
                doc[key] = cat.rows(dsn, db, q if q != 'pg_database' else 'pg_database datacl')
        return json.dumps(doc) + '\n'
    if 'SELECT current_database()' in sql:
        cat.observe(dsn, db)
        return json.dumps([{'current_database': db}]) + '\n'
    cat.observe(dsn, db)
    return json.dumps(cat.rows(dsn, db, sql)) + '\n'


def catalog_pg_read(handler, extra_controls=()):
    catalog = _Dl27Catalog(extra_controls=extra_controls)

    def wrapped(dsn, db, sql, params=()):
        if _probe_sql(sql, params):
            try:
                result = handler(dsn, db, sql, params)
            except Exception:
                catalog.observe(dsn, db, failed=(sql == 'SELECT current_database()'))
                raise
            catalog.observe(dsn, db, failed=False)
            return result
        catalog.observe(dsn, db)
        return catalog.rows(dsn, db, sql)

    return wrapped


def _probe_log_lines(log_path, log_style='full'):
    out = []
    for ln in log_path.read_text(encoding='utf-8').splitlines():
        if log_style == 'pair':
            u, d, sql_part = ln.split('|', 2)
            entry = f'{u}|{d}'
        elif log_style == 'user':
            u, sql_part = ln.split('|', 1)
            entry = u
        else:
            sql_part = ln.split('|', 6)[-1]
            entry = ln
        if 'SELECT current_database()' in sql_part or 'datname = ANY' in sql_part:
            out.append(entry)
    return out


def write_psql_stub(path, log=None, fail_web=None, web_created_flag=None, web_db='web', fail_file=None, fail_engine=None, fail_all=None, log_style='full', extra_controls=(), rotation_auth=False, include_engine_on_megaui=False, migrator_user='migrate', exclude_engine=False):
    state_path = path.parent / '.dl27-catalog-state'
    if state_path.exists():
        state_path.unlink()
    cfg = {
        'log': str(log) if log else '',
        'fail_web': str(fail_web) if fail_web else '',
        'web_created_flag': str(web_created_flag) if web_created_flag else '',
        'web_db': web_db,
        'fail_file': str(fail_file) if fail_file else '',
        'fail_engine': str(fail_engine) if fail_engine else '',
        'fail_all': str(fail_all) if fail_all else '',
        'log_style': log_style,
        'extra_controls': sorted(extra_controls),
        'rotation_auth': bool(rotation_auth),
        'include_engine_on_megaui': bool(include_engine_on_megaui),
        'migrator_user': migrator_user,
        'exclude_engine': bool(exclude_engine),
    }
    body = 'import fcntl, json, os, sys\n\nsql = sys.stdin.read()\nuser = os.environ.get("PGUSER", "")\nfor arg in sys.argv[1:]:\n    if arg.startswith(("postgresql://", "postgres://")) and "@" in arg:\n        user = arg.split("://", 1)[1].split("@", 1)[0]\ndb = os.environ.get("PGDATABASE", "")\nlog = CFG["log"]\nfail_web = CFG["fail_web"]\nweb_created_flag = CFG["web_created_flag"]\nweb_db = CFG["web_db"]\nfail_file = CFG["fail_file"]\nfail_engine = CFG["fail_engine"]\nfail_all = CFG["fail_all"]\nlog_style = CFG["log_style"]\nextra_controls = CFG["extra_controls"]\nrotation_auth = CFG["rotation_auth"]\ninclude_engine_on_megaui = CFG["include_engine_on_megaui"]\nmigrator_user = CFG["migrator_user"]\n\nif rotation_auth and os.environ.get("PGPASSWORD", "").startswith("invalid-"):\n    sys.stderr.write("password authentication failed for user\\n")\n    sys.exit(2)\n\nstate_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".dl27-catalog-state")\n_lock_fd = os.open(state_path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)\nfcntl.flock(_lock_fd, fcntl.LOCK_EX)\ntry:\n    state = {"admin": "", "users": [], "dbs": [], "biz": [], "web_users": [], "init_users": [], "done": False}\n    if os.path.exists(state_path):\n        with open(state_path, encoding="utf-8") as sfh:\n            raw_state = sfh.read()\n        loaded = json.loads(raw_state) if raw_state.strip() else {}\n        reset = bool(loaded.get("done") and "SELECT current_database()" in sql)\n        if not reset and loaded.get("admin") and user == loaded.get("admin") and db == "postgres" and "SELECT current_database()" in sql:\n            reset = True\n        if not reset and loaded:\n            state.update(loaded)\n    if not state.get("admin") and db == "postgres" and "SELECT current_database()" in sql and user not in ("init", "reader"):\n        state["admin"] = user\n\n    users = set(state.get("users") or [])\n    dbs = set(state.get("dbs") or [])\n    biz = [tuple(x) for x in (state.get("biz") or [])]\n    web_users = set(state.get("web_users") or [])\n    init_users = set(state.get("init_users") or [])\n    if db == web_db and "SELECT current_database()" in sql and user and user not in ("reader", "engine", "init", migrator_user) and user != state.get("admin"):\n        web_users.add(user)\n    if "datname = ANY" in sql and user:\n        init_users.add(user)\n    if "SELECT current_database()" in sql and db not in ("", "postgres", "views", web_db) and user not in ("", "reader", "engine", "init", migrator_user):\n        if (user, db) not in biz:\n            biz.append((user, db))\n    state["web_users"] = sorted(web_users)\n    state["init_users"] = sorted(init_users)\n    state["biz"] = [list(x) for x in biz]\n\n    def _save_state(done=False):\n        if done:\n            state["done"] = True\n        tmp_path = f"{state_path}.{os.getpid()}.tmp"\n        with open(tmp_path, "w", encoding="utf-8") as sfh:\n            sfh.write(json.dumps(state))\n        os.replace(tmp_path, state_path)\n\n    if log:\n        sql_one = sql.replace("\\n", " ")\n        with open(log, "a", encoding="utf-8") as fh:\n            if log_style == "pair":\n                fh.write(f"{user}|{db}|{sql_one}\\n")\n            elif log_style == "user":\n                fh.write(f"{user}|{sql_one}\\n")\n            else:\n                fh.write("|".join([\n                    user, db, os.environ.get("PGPASSWORD", ""), os.environ.get("PGSSLMODE", ""),\n                    os.environ.get("PGSSLROOTCERT", ""), os.environ.get("PGAPPNAME", ""), sql_one,\n                ]) + "\\n")\n\n    if fail_engine and user == "engine" and os.path.exists(fail_engine):\n        _save_state()\n        sys.exit(1)\n    if fail_all and os.path.exists(fail_all):\n        _save_state()\n        sys.exit(1)\n    if fail_file and os.path.exists(fail_file):\n        _save_state()\n        sys.exit(2)\n    if fail_web and db == web_db and os.path.exists(fail_web):\n        _save_state()\n        sys.exit(2)\n    if web_created_flag and db == web_db and not os.path.exists(web_created_flag):\n        _save_state()\n        sys.exit(2)\n\n    if user:\n        users.add(user)\n    if db:\n        dbs.add(db)\n    state["users"] = sorted(users)\n    state["dbs"] = sorted(dbs)\n    _save_state(done=bool("__dl85_batch__" in sql and "pg_roles" in sql and "pg_database" in sql))\nfinally:\n    fcntl.flock(_lock_fd, fcntl.LOCK_UN)\n    os.close(_lock_fd)\n\nif "SELECT current_user" in sql:\n    print(user)\n    raise SystemExit(0)\nif rotation_auth and "is_bypass" in sql:\n    print(json.dumps([{"is_super": True, "is_bypass": True}]))\n    raise SystemExit(0)\nif rotation_auth and "ALTER" in sql:\n    raise SystemExit(0)\nif "SELECT current_database()" in sql:\n    print(json.dumps([{"current_database": db}]))\n    raise SystemExit(0)\nif "datname = ANY" in sql:\n    absent = bool((fail_web and os.path.exists(fail_web)) or (web_created_flag and not os.path.exists(web_created_flag)))\n    print("[]" if absent else json.dumps([{"datname": web_db}]))\n    raise SystemExit(0)\n\nweb_absent = bool((fail_web and os.path.exists(fail_web)) or (web_created_flag and not os.path.exists(web_created_flag)))\nadmin_u = state.get("admin") or "control"\nbiz_pairs = biz or [("app", "a")]\nweb_u = sorted(web_users)[0] if web_users else "web"\ninit_u = sorted(init_users)[0] if init_users else "init"\nmegaui = bool((users & {"web", "migrate", "init", migrator_user}) or web_users or (web_db in dbs))\nmanaged = {u for u, _ in biz_pairs}\nmanaged_dbs = [d for _, d in biz_pairs]\ncontrols = {admin_u} | set(extra_controls)\nif "engine" in users:\n    controls.add("engine")\nif "reader" in users:\n    controls.add("reader")\nif "viewer" in users or "views" in dbs:\n    managed.add("viewer")\n    managed_dbs.append("views")\nif not CFG.get("exclude_engine") and "reader" in users and ("viewer" in users or "views" in dbs):\n    controls.add("engine")\nif megaui:\n    managed.add(web_u)\n    managed_dbs.append(web_db)\n    if init_u in users or init_users or migrator_user in users or web_absent:\n        controls.update((migrator_user, init_u) + (("engine",) if include_engine_on_megaui else ()))\nroles = sorted(managed | controls | {"control", "reader", "viewer", "web", "migrate", "engine", "init", "app"})\nrole_oids = {r: 16385 + i for i, r in enumerate(roles)}\n\ndef _role_rows():\n    return [{\n        "oid": role_oids[role], "role": role, "superuser": False, "inherit": True, "login": True,\n        "create_role": role == admin_u, "create_db": True, "bypass_rls": False,\n        "connlimit": 4 if role in (migrator_user, "migrate", "engine") else -1, "signal": role == admin_u,\n    } for role in roles]\n\ndef _member_rows():\n    rows = [{"grantor_oid": role_oids[admin_u], "member": admin_u, "parent": role, "admin": True,\n             "direct_inherit": False, "direct_set": False, "inherit": False, "set_option": False}\n            for role in sorted(managed)]\n    if init_u != admin_u:\n        rows.append({"grantor_oid": role_oids[admin_u], "member": init_u, "parent": admin_u, "admin": False,\n                     "direct_inherit": False, "direct_set": True, "inherit": False, "set_option": True})\n    return rows\n\ndef _db_rows():\n    direct_oids = [role_oids[r] for r in sorted(managed | controls)]\n    rows = [{"db": "postgres", "db_oid": 1, "owner": admin_u, "acl": None, "settings": [],\n             "datallowconn": True, "datconnlimit": -1, "public_connect": False, "direct_oids": [], "grantee_oids": [],\n             "active": [], "dependencies": []}]\n    for idx, name in enumerate(managed_dbs, start=1):\n        if name == web_db and web_absent:\n            continue\n        rows.append({"db": name, "db_oid": 16400 + idx, "owner": admin_u, "acl": ["snapshot"], "settings": [],\n                     "datallowconn": True, "datconnlimit": -1, "public_connect": False,\n                     "direct_oids": direct_oids, "grantee_oids": direct_oids,\n                     "active": [], "dependencies": []})\n    return rows\n\ndef _acl_rows():\n    return [{"schema": "public", "nspowner": role_oids[admin_u], "nspacl": None, "relname": None, "relacl": None, "owner": None, "kind": None, "nspoid": 2200, "reloid": None}]\n\ndef _default_acl_rows():\n    if db == web_db:\n        return [{"role": r, "schema": "public", "objtype": objt, "acl": [f"{web_u}={bits}/{r}"]}\n                for r in sorted(controls) for objt, bits in (("r", "arwd"), ("S", "rU"))]\n    return []\n\nif "__dl85_batch__" in sql:\n    doc = {}\n    if "pg_roles" in sql:\n        doc["roles"] = _role_rows()\n    if "pg_auth_members" in sql:\n        doc["members"] = _member_rows()\n    if "pg_database" in sql:\n        doc["dbs"] = _db_rows()\n    if "pg_namespace" in sql and "relacl" in sql:\n        doc["acl"] = _acl_rows()\n    if "pg_default_acl" in sql:\n        doc["default_acl"] = _default_acl_rows()\n    print(json.dumps(doc))\n    raise SystemExit(0)\n\nif "LOCK TABLE" in sql and "DO $dl$" in sql:\n    print(\'[{\\"oid\\":2200,\\"schema\\":\\"public\\",\\"allowed\\":true}]\\n[]\\n[{\\"oid\\":2200,\\"schema\\":\\"public\\",\\"allowed\\":true}]\\n[]\')\n    raise SystemExit(0)\nif "pg_prepared_xacts" in sql:\n    print("[]")\n    raise SystemExit(0)\nif "AS server_version_num" in sql:\n    rows = [{"server_version_num": 160000}]\nelif "has_database_privilege" in sql and "AS create_db" in sql:\n    rows = [{"create_db": True, "owners": True, "acl": True, "no_large_objects": True, "acls": _acl_rows(), "default_acls": _default_acl_rows()}]\nelif "has_sequence_privilege" in sql:\n    rows = []\nelif "has_usage" in sql and "has_create" in sql:\n    oid_to_role = {v: k for k, v in role_oids.items()}\n    in_part = sql.split("r.oid IN (", 1)[1].split(")", 1)[0]\n    rows = [{"role": oid_to_role[int(tok.strip())], "has_usage": True, "has_create": True}\n            for tok in in_part.split(",") if tok.strip()]\nelif "has_schema_privilege" in sql or "has_database_privilege" in sql:\n    rows = [{"allowed": True}]\nelif "pg_default_acl" in sql:\n    rows = _default_acl_rows()\nelif "pg_namespace" in sql:\n    rows = _acl_rows()\nelif "pg_auth_members" in sql:\n    rows = _member_rows()\nelif "pg_roles" in sql:\n    rows = _role_rows()\nelif "pg_database" in sql:\n    rows = _db_rows()\nelse:\n    sys.stderr.write(sql)\n    sys.exit(2)\nprint(json.dumps(rows))\n'
    path.write_text('#!' + sys.executable + '\nCFG = ' + repr(cfg) + '\n' + body, encoding='utf-8')
    path.chmod(0o755)
    return path


def write_authority_docker_stub(path):
    """Share DL-15 Docker state across public CLI invocations within one fixture."""
    body = r"""
import json
from pathlib import Path
import sys

sys.path.insert(0, SCRIPTS)
from tests.test_manifest_and_status import FakeDocker

root = Path(__file__).resolve().parents[1]
args = sys.argv[1:]
with (root / 'docker.log').open('a', encoding='utf-8') as log:
    print(*args, file=log)

if args[:2] == ['compose', '-p']:
    if 'up' in args and (root / 'fail-up').exists():
        print('up failed', file=sys.stderr)
        sys.exit(1)
    if '--format' in args and '--quiet' not in args:
        model = Path(args[args.index('-f') + 1])
        sys.stdout.write(model.read_text(encoding='utf-8'))
    sys.exit(0)

state = root / 'docker-state.json'
docker = FakeDocker()
fields = ('counter', 'images', 'containers', 'volumes')
if state.exists():
    saved = json.loads(state.read_text(encoding='utf-8'))
    for field in fields:
        setattr(docker, field, saved[field])
rc, out, err = docker.run(*args)
state.write_text(json.dumps({key: getattr(docker, key) for key in fields}), encoding='utf-8')
sys.stdout.write(out)
sys.stderr.write(err)
sys.exit(rc)
"""
    path.write_text(f'#!{sys.executable} -B\nSCRIPTS = {str(STAGE / "scripts")!r}\n' + body, encoding='utf-8')
    path.chmod(0o755)


class External(unittest.TestCase):
    def test_dl27_schema_secret_nonpersistent_and_required_admin_enforced(self):
        for key in config():
            spec = options_schema.OPTIONS[key]
            self.assertTrue(spec['secret'])
            self.assertFalse(spec['persist'])
        self.assertTrue(options_schema.OPTIONS['database.external_admin_url']['required_external'])
        self.assertFalse(options_schema.OPTIONS['database.external_export_url'].get('required_external'))

        with self.assertRaises(options_schema.ConfigError) as err:
            options_schema.load_state(
                cli_values={
                    'deployment.mode': 'storage-only',
                    'database.mode': 'external',
                    'database.external_mega2_url': url('app', 'a'),
                },
                environ={},
            )
        self.assertEqual(err.exception.code, 'EXTERNAL_PG_MISSING_ADMIN_URL')

        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            app_f = write_secret(tmp / 'app.dsn', url('app', 'a'))
            adm_f = write_secret(tmp / 'admin.dsn', url('control', 'postgres'))
            env = {
                'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(tmp / 'deploy'),
            }
            for extra in (['--print-config'], []):
                missing = subprocess.run(
                    [
                        str(SCRIPT),
                        '--non-interactive',
                        '--set', 'deployment.project_name=alpha',
                        '--mode', 'storage-only',
                        '--set', 'database.mode=external',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        *extra,
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(missing.returncode, 2, missing.stderr)
                self.assertEqual(json.loads(missing.stderr)['error']['code'], 'EXTERNAL_PG_MISSING_ADMIN_URL')

            ok = subprocess.run(
                [
                    str(SCRIPT),
                    '--non-interactive',
                    '--set', 'deployment.project_name=alpha',
                    '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--print-config',
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            doc = json.loads(ok.stdout)
            self.assertEqual(doc['values']['database.mode'], 'external')
            self.assertEqual(doc['values']['database.external_admin_url'], '<redacted>')
            self.assertNotIn('p%25', ok.stdout)

    def test_dl27_storage_no_website_requires_admin(self):
        values = {'database.external_mega2_url': url('app', 'a')}
        with self.assertRaisesRegex(ValueError, 'ADMIN'):
            sm.external_plan(values, 'storage-only')
        values['database.external_admin_url'] = url('control', 'postgres')
        plan = sm.external_plan(values, 'storage-only')
        self.assertEqual(plan['urls']['export'], values['database.external_admin_url'])
        self.assertEqual(set(plan['managed_dbs']), {'a'})
        self.assertNotIn('megaui', plan['urls'])

    def test_dl27_full_separation_no_local_password(self):
        values = config()
        plan = sm.external_plan(values, 'megaui')
        env = sm.external_env(plan, {})
        self.assertEqual(env['mega2']['MEGA_DATABASE__DB_URL'], url('app', 'a'))
        self.assertEqual(env['mega2']['MEGA_DATABASE__VIEWS_URL'], url('viewer', 'views'))
        self.assertEqual(env['megaui-next']['DATABASE_URL'], url('web', 'web'))
        self.assertEqual(env['website-db-init'], {'DATABASE_URL': url('migrate', 'web'), 'DATABASE_ADMIN_URL': url('init', 'postgres')})
        self.assertEqual(env['mega2-migrator']['MEGA_DATABASE__DB_URL'], url('engine', 'a'))
        for forbidden in ('POSTGRES_PASSWORD', 'control:', 'reader:', '%2525'):
            self.assertNotIn(forbidden, json.dumps(env))
        self.assertNotIn('postgres', env)

    def test_dl27_prebuilt_least_privilege_and_dependencies(self):
        values = config()
        del values['database.external_db_init_admin_url']
        values['database.external_prebuilt'] = True
        plan = sm.external_plan(values, 'megaui')
        calls = []

        def connect(dsn, sql):
            calls.append((dsn, sql))
            return sql == 'SELECT current_database()' and dsn in (url('app', 'a'), url('web', 'web'), url('viewer', 'views'))

        sm.check_business(plan, connect)
        self.assertEqual(len(calls), 3)
        model = {
            'services': {
                'postgres': {},
                'website-db-init': {},
                'megaui-next': {'depends_on': ['website-db-init', 'mega2']},
                'mega2': {'depends_on': {'postgres': {}, 'redis': {}}},
                'redis': {},
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
        }
        rendered = compose_gen.external_compose(model, Path('/nonexistent'), plan, sm.external_env(plan, {}))
        self.assertNotIn('postgres', rendered['services'])
        self.assertNotIn('website-db-init', rendered['services'])
        self.assertNotIn('postgres', rendered.get('volumes', {}))
        self.assertNotIn('mega2-postgres', rendered.get('volumes', {}))
        self.assertNotIn('postgres', json.dumps(rendered))
        self.assertEqual(rendered['services']['megaui-next']['depends_on'], ['mega2'])
        self.assertIn('redis', rendered['services']['mega2']['depends_on'])

    def test_dl27_reject_malformed_or_ambiguous_identity(self):
        for bad in ('redis://u:p@pg.invalid/a', url('app', 'a') + '%0a', url('app', 'a') + '&user=other',
                    url('app', 'a') + '%xx', url('app', 'a').replace('pg.invalid', 'second.invalid')):
            values = config()
            values['database.external_mega2_url'] = bad
            with self.assertRaises(ValueError) as caught:
                sm.external_plan(values, 'megaui')
            self.assertNotIn('p%25', str(caught.exception))

    def test_dl27_external_rotation_resume_keeps_query_and_identity(self):
        values = dict(config(), **{'deployment.mode': 'megaui'})
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            deploy_dir = tmp / 'deploy'
            root = deploy_dir / 'secrets' / 'alpha'
            env = sm.external_env(sm.external_plan(values, 'megaui'), {})
            sm.publish(root, env)
            previous = (root / 'megaui-next.env').read_bytes()

            biz_file = write_secret(tmp / 'biz.dsn', url('app', 'a').split('?')[0] + '?application_name=a%20b')
            admin_file = write_secret(tmp / 'adm.dsn', url('control', 'postgres').split('?')[0] + '?application_name=a%20b')

            state = {'pw': 'p%@$'}

            def fake_psql(command, payload='', env=None):
                dsn = command[-1]
                pw = env['PGPASSWORD']
                sql = payload.strip()
                if sql.startswith('ALTER ROLE "app" PASSWORD '):
                    pending = json.loads((root / sm.WAL).read_text())['pending_new_secret']
                    self.assertIn("'SCRAM-SHA-256$4096:", sql)
                    self.assertNotIn(pending, sql)
                    self.assertNotIn('ALTER USER', sql)
                    self.assertNotIn('p%@$', sql)
                    self.assertEqual(dsn, 'postgresql://control@pg.invalid:5432/postgres?application_name=a%20b&sslmode=require')
                    self.assertEqual(pw, 'p%@$')
                    state['pw'] = pending
                    raise InterruptedError()
                if dsn.startswith('postgresql://control@'):
                    self.assertEqual(dsn, 'postgresql://control@pg.invalid:5432/postgres?application_name=a%20b&sslmode=require')
                    if pw != 'p%@$':
                        raise sm.Refusal('AUTH_REJECTED')
                    return 'control\n'
                self.assertIn(dsn, (
                    'postgresql://app@pg.invalid:5432/a?application_name=a%20b&sslmode=require',
                    'postgresql://app@pg.invalid:5432/a?sslmode=require&application_name=a%20b',
                ))
                self.assertIn('SELECT current_user', sql)
                if pw != state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                return 'app\n'

            base_args = [
                '--non-interactive', '-p', 'alpha', '--mode', 'megaui',
                '--deploy-dir', str(deploy_dir),
                '--set', 'database.sslmode=require',
                '--secret-file', f'database.external_mega2_url={biz_file}',
                '--secret-file', f'database.external_admin_url={admin_file}',
            ]
            with patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, 'quiet', side_effect=fake_psql):
                with self.assertRaises(InterruptedError):
                    sm.cli(base_args + ['--regenerate-secrets'])
                self.assertTrue((root / sm.WAL).exists())
                pending = json.loads((root / sm.WAL).read_text())['pending_new_secret']

                # Inconclusive transport failure on negative control must keep WAL intact.
                calls = []
                def inconclusive_psql(command, payload='', env=None):
                    calls.append(env['PGPASSWORD'])
                    if len(calls) == 1:
                        return 'app\n'
                    raise sm.Refusal('PROBE_FAILED')

                with patch.object(sm, 'quiet', side_effect=inconclusive_psql):
                    with self.assertRaises(sm.Refusal) as err:
                        sm.cli(['--non-interactive', '-p', 'alpha', '--mode', 'megaui', '--deploy-dir', str(deploy_dir)])
                    self.assertEqual(err.exception.code, 'PROBE_FAILED')
                self.assertTrue((root / sm.WAL).exists())

                # Clean resume via real dispatcher completes publication and clears WAL.
                sm.cli(['--non-interactive', '-p', 'alpha', '--mode', 'megaui', '--deploy-dir', str(deploy_dir)])
            self.assertFalse((root / sm.WAL).exists())
            self.assertEqual((root / 'megaui-next.env').read_bytes(), previous)
            self.assertIn('?sslmode=require&application_name=a%20b', (root / 'mega2.env').read_text())
            self.assertIn(pending, (root / 'mega2.env').read_text())

        # Claude P2-3: resuming a pre-alter WAL with --set database.sslmode=verify-full and a caller DSN
        # lacking sslmode applies sslmode=verify-full to login probes & ALTER ROLE instead of downgrading.
        with TemporaryDirectory() as temp2:
            tmp2 = Path(temp2)
            deploy_dir2 = tmp2 / 'deploy'
            root2 = deploy_dir2 / 'secrets' / 'alpha2'
            plan2 = sm.external_plan(dict(config(), **{'deployment.mode': 'storage-only'}), 'storage-only')
            sm.publish(root2, sm.external_env(plan2, {}))
            biz2 = write_secret(tmp2 / 'biz2.dsn', url('app', 'a').split('?')[0] + '?application_name=a%20b')
            adm2 = write_secret(tmp2 / 'adm2.dsn', url('control', 'postgres').split('?')[0] + '?application_name=a%20b')
            seen_dsns = []
            vf_state = {'pw': 'p%@$'}

            def pre_alter_crash_psql(command, payload='', env=None):
                dsn = command[-1]
                pw = env['PGPASSWORD']
                seen_dsns.append(dsn)
                if payload.strip().startswith('ALTER ROLE "app" PASSWORD '):
                    raise InterruptedError('crash before alter')
                if pw != vf_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                return 'control\n' if dsn.startswith('postgresql://control@') else 'app\n'

            with patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, 'quiet', side_effect=pre_alter_crash_psql):
                with self.assertRaises(InterruptedError):
                    sm.cli([
                        '--non-interactive', '-p', 'alpha2', '--mode', 'storage-only',
                        '--deploy-dir', str(deploy_dir2),
                        '--set', 'database.sslmode=require',
                        '--secret-file', f'database.external_mega2_url={biz2}',
                        '--secret-file', f'database.external_admin_url={adm2}',
                        '--regenerate-secrets',
                    ])
            self.assertTrue((root2 / sm.WAL).exists())
            seen_dsns.clear()

            def resume_vf_psql(command, payload='', env=None):
                dsn = command[-1]
                pw = env['PGPASSWORD']
                seen_dsns.append(dsn)
                if payload.strip().startswith('ALTER ROLE "app" PASSWORD '):
                    vf_state['pw'] = json.loads((root2 / sm.WAL).read_text())['pending_new_secret']
                    return ''
                if pw != vf_state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                return 'control\n' if dsn.startswith('postgresql://control@') else 'app\n'

            with patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, 'quiet', side_effect=resume_vf_psql):
                sm.cli([
                    '--non-interactive', '-p', 'alpha2', '--mode', 'storage-only',
                    '--deploy-dir', str(deploy_dir2),
                    '--set', 'database.sslmode=verify-full',
                    '--secret-file', f'database.external_mega2_url={biz2}',
                    '--secret-file', f'database.external_admin_url={adm2}',
                ])
            self.assertFalse((root2 / sm.WAL).exists())
            self.assertTrue(seen_dsns)
            self.assertTrue(all('sslmode=verify-full' in d for d in seen_dsns), seen_dsns)

    def test_dl27_init_uses_selected_database(self):
        wrapper = legacy_website_db_init_node_wrapper()
        for target in ('megaui-prod', 'mega.ui', 'Team-Web'):
            with self.subTest(target=target), TemporaryDirectory() as temp:
                values = config()
                values['database.external_megaui_url'] = url('web', target)
                values['database.external_migrator_url'] = url('migrate', target)
                plan = sm.external_plan(values, 'megaui')
                model = {'services': {'website-db-init': {'command': ['/bin/sh', '-ec', wrapper]}}}
                rendered = compose_gen.external_compose(model, Path('/nonexistent'), plan, sm.external_env(plan, {}))
                cmd = rendered['services']['website-db-init']['command']
                self.assertNotIn('CREATE DATABASE megaui', cmd[-1])
                bindir = Path(temp) / 'bin'
                bindir.mkdir()
                out = Path(temp) / 'node_eval.js'
                pnpm_out = Path(temp) / 'pnpm_args.txt'
                stub = bindir / 'node'
                stub.write_text('#!/bin/sh\nprintf "%s" "$2" > "$NODE_EVAL_OUT"\n', encoding='utf-8')
                stub.chmod(0o755)
                pnpm_stub = bindir / 'pnpm'
                pnpm_stub.write_text('#!/bin/sh\nprintf "%s" "$*" > "$PNPM_EVAL_OUT"\n', encoding='utf-8')
                pnpm_stub.chmod(0o755)
                env = {'PATH': f'{bindir}:/bin:/usr/bin', 'NODE_EVAL_OUT': str(out), 'PNPM_EVAL_OUT': str(pnpm_out)}
                proc = subprocess.run(
                    [cmd[0], cmd[1], 'cd() { :; }\n' + cmd[2]],
                    env=env, text=True, capture_output=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                js = out.read_text(encoding='utf-8')
                self.assertIn(f'"SELECT 1 FROM pg_database WHERE datname = \'{target}\'"', js)
                self.assertIn(f'\'CREATE DATABASE "{target}"\'', js)
                self.assertEqual(pnpm_out.read_text(encoding='utf-8'), 'exec drizzle-kit migrate')
        plan = sm.external_plan(config(), 'megaui')
        for bad_cmd in (['/bin/sh', '-ec', 'echo noop'], [], 'echo noop'):
            with self.assertRaises(sm.Refusal):
                compose_gen.external_compose({'services': {'website-db-init': {'command': bad_cmd}}},
                                             Path('/nonexistent'), plan, sm.external_env(plan, {}))

    def test_dl27_ambiguous_ssl_and_control_identity(self):
        for bad in (url('app', 'a').replace('require', 'bad'), url('app', 'a').replace('pg.invalid', 'other@pg.invalid')):
            with self.assertRaises(sm.Refusal):
                sm.pg_parts(bad)
        values = config()
        values['database.external_admin_url'] = url('app', 'postgres')
        with self.assertRaises(sm.Refusal) as caught_ov:
            sm.external_plan(values, 'megaui')
        self.assertEqual(caught_ov.exception.code, 'EXTERNAL_PG_ROLE_OVERLAP')

        maint = config()
        maint['database.external_views_url'] = url('viewer', 'postgres')
        with self.assertRaises(sm.Refusal) as caught_mt:
            sm.external_plan(maint, 'storage-only')
        self.assertEqual(caught_mt.exception.code, 'MAINTENANCE_DATABASE')

        mig_mis = dict(config(), **{'database.external_prebuilt': False})
        mig_mis['database.external_migrator_url'] = url('migrate', 'other_web')
        with self.assertRaises(sm.Refusal) as caught_mg:
            sm.external_plan(mig_mis, 'megaui')
        self.assertEqual(caught_mg.exception.code, 'MIGRATOR_TARGET_MISMATCH')

    def test_dl27_query_merge_preserves_octets(self):
        original = url('app', 'a')
        self.assertEqual(sm.with_sslmode(original, 'verify-full'), original)
        self.assertEqual(sm.with_sslmode(original.split('?')[0], 'require'), original.split('?')[0] + '?sslmode=require')
        self.assertEqual(sm.with_sslmode(original.split('?')[0] + '?', 'require'), original.split('?')[0] + '?sslmode=require')

    def test_dl27_non_prebuilt_vs_prebuilt_website_db_verification(self):
        base = dict(config(), **{'deployment.mode': 'megaui', 'database.external_prebuilt': False})

        def absent_web_pg_read(dsn, db, sql, params=()):
            if dsn == url('web', 'web'):
                raise sm.Refusal('PROBE_FAILED')
            if dsn == url('init', 'postgres'):
                self.assertEqual(db, 'postgres')
                self.assertEqual(params, (['web'],))
                return []
            return [{'current_database': db}]

        with patch.object(sm, 'pg_read', side_effect=catalog_pg_read(absent_web_pg_read, extra_controls=('migrate', 'engine'))) as mocked:
            plan = sm.verify_external(base)
        self.assertFalse(plan['prebuilt'])
        probe_calls = [call for call in mocked.call_args_list
                       if call.args[2] == 'SELECT current_database()' or 'datname = ANY' in call.args[2]]
        self.assertEqual(len(probe_calls), 6)

        def bad_admin_pg_read(dsn, db, sql, params=()):
            if dsn == url('control', 'postgres'):
                raise sm.Refusal('AUTH_REJECTED')
            return [{'current_database': db}]

        with patch.object(sm, 'pg_read', side_effect=catalog_pg_read(bad_admin_pg_read, extra_controls=('migrate', 'engine'))):
            with self.assertRaises(sm.Refusal) as caught:
                sm.verify_external(base)
            self.assertEqual(caught.exception.code, 'EXTERNAL_PG_ADMIN_UNREACHABLE')

        def bad_export_pg_read(dsn, db, sql, params=()):
            if dsn == url('reader', 'postgres'):
                raise sm.Refusal('AUTH_REJECTED')
            return [{'current_database': db}]

        with patch.object(sm, 'pg_read', side_effect=catalog_pg_read(bad_export_pg_read, extra_controls=('migrate', 'engine'))):
            with self.assertRaises(sm.Refusal) as caught:
                sm.verify_external(base)
            self.assertEqual(caught.exception.code, 'EXTERNAL_PG_EXPORT_UNREACHABLE')

        def existing_web_bad_auth_pg_read(dsn, db, sql, params=()):
            if dsn == url('web', 'web'):
                raise sm.Refusal('PROBE_FAILED')
            if dsn == url('init', 'postgres'):
                return [{'datname': 'web'}]
            return [{'current_database': db}]

        with patch.object(sm, 'pg_read', side_effect=catalog_pg_read(existing_web_bad_auth_pg_read, extra_controls=('migrate', 'engine'))):
            with self.assertRaises(sm.Refusal) as caught:
                sm.verify_external(base)
            self.assertEqual(caught.exception.code, 'EXTERNAL_PG_BUSINESS_UNREACHABLE')

        def failing_init_pg_read(dsn, db, sql, params=()):
            if dsn in (url('web', 'web'), url('init', 'postgres')):
                raise sm.Refusal('PROBE_FAILED')
            return [{'current_database': db}]

        with patch.object(sm, 'pg_read', side_effect=catalog_pg_read(failing_init_pg_read, extra_controls=('migrate', 'engine'))):
            with self.assertRaises(sm.Refusal) as caught:
                sm.verify_external(base)
            self.assertEqual(caught.exception.code, 'PROBE_FAILED')

        prebuilt_vals = dict(base, **{'database.external_prebuilt': True})
        del prebuilt_vals['database.external_db_init_admin_url']
        with patch.object(sm, 'pg_read', side_effect=catalog_pg_read(absent_web_pg_read, extra_controls=('engine',))) as mocked:
            with self.assertRaises(sm.Refusal) as caught:
                sm.verify_external(prebuilt_vals)
            self.assertEqual(caught.exception.code, 'EXTERNAL_PG_BUSINESS_UNREACHABLE')
        self.assertTrue(all(call.args[0] != url('init', 'postgres') for call in mocked.call_args_list))

        with patch.object(sm, 'pg_read', side_effect=catalog_pg_read(
                lambda dsn, db, sql, params=(): [{'current_database': db}], extra_controls=('engine',))):
            plan = sm.verify_external(prebuilt_vals)
        self.assertTrue(plan['prebuilt'])

    def test_dl27_stub_psql_verify_external_and_plus_preservation(self):
        values = dict(config('sslrootcert=%2Fcerts%2Fca+blue.pem'), **{'deployment.mode': 'megaui', 'database.external_prebuilt': True})
        with TemporaryDirectory() as temp:
            bindir = Path(temp) / 'bin'
            bindir.mkdir()
            log = Path(temp) / 'psql.log'
            fail_web = Path(temp) / 'fail_web'
            write_psql_stub(bindir / 'psql', log=log, fail_web=fail_web, extra_controls=('engine',))
            with patch.dict(os.environ, {'PATH': f'{bindir}:{os.environ["PATH"]}'}):
                plan = sm.verify_external(values)
                env = sm.external_env(plan, {})
                self.assertIn('ca+blue.pem', env['mega2']['MEGA_DATABASE__DB_URL'])
                entries = _probe_log_lines(log, 'full')
                self.assertEqual(len(entries), 5)
                for line in entries:
                    user, db, pw, sslmode, rootcert, appname, sql = line.split('|', 6)
                    self.assertIn(user, ('control', 'reader', 'app', 'web', 'viewer'))
                    self.assertEqual(pw, 'p%@$')
                    self.assertEqual(sslmode, 'require')
                    self.assertEqual(rootcert, '/certs/ca+blue.pem')
                    self.assertEqual(appname, 'a b')
                    self.assertTrue(sql.startswith('BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY;'))
                log.write_text('', encoding='utf-8')
                non_prebuilt = dict(values, **{'database.external_prebuilt': False})
                fail_web.write_text('1', encoding='utf-8')
                sm.verify_external(non_prebuilt)
                users = [ln.split('|', 1)[0] for ln in _probe_log_lines(log, 'full')]
                self.assertEqual(users, ['control', 'reader', 'app', 'web', 'init', 'viewer'])

    def test_dl27_secrets_mgr_cli_external_install_and_failures(self):
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            psql_log = tmp / 'psql.log'
            docker_log = tmp / 'docker.log'
            base_model = {
                'services': {
                    'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1', 'depends_on': {'postgres': {}, 'redis': {}},
                              'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2'}},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
            }
            (tmp / 'base.json').write_text(json.dumps(base_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', log=psql_log, log_style='pair')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "up" ] && [ -n "$COMPOSE_PROFILES" ]; then exit 7; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "' + str(tmp / 'base.json') + '"; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            app_f = write_secret(tmp / 'app.dsn', url('app', 'a'))
            adm_f = write_secret(tmp / 'adm.dsn', url('control', 'postgres'))
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'COMPOSE_PROFILES': 'upgrade',
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(tmp / 'deploy'),
            }

            # Missing admin URL fails closed at CLI entrypoint.
            bad = subprocess.run(
                [
                    sys.executable, '-I', '-B', str(SECRETS_MGR_PY),
                    '--non-interactive', '-p', 'extproj', '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                ],
                cwd=str(STAGE),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(bad.returncode, 2, bad.stderr)
            self.assertEqual(json.loads(bad.stderr)['error']['code'], 'EXTERNAL_PG_MISSING_ADMIN_URL')
            self.assertFalse((tmp / 'deploy').exists())

            # Full storage-only external installation succeeds and strips postgres.
            good = subprocess.run(
                [
                    sys.executable, '-I', '-B', str(SECRETS_MGR_PY),
                    '--non-interactive', '-p', 'extproj', '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={tmp / "base.json"}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ],
                cwd=str(STAGE),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(good.returncode, 0, good.stderr)
            sec_root = tmp / 'deploy' / 'secrets' / 'extproj'
            self.assertFalse((sec_root / 'postgres.env').exists())
            self.assertEqual(sm.read_env(sec_root / 'mega2.env')['MEGA_DATABASE__DB_URL'], url('app', 'a'))
            rendered = json.loads((sec_root / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
            self.assertNotIn('postgres', rendered['services'])
            self.assertNotIn('mega2-postgres', rendered.get('volumes', {}))
            self.assertNotIn('mega2_local_password', json.dumps(rendered))
            self.assertNotIn('POSTGRES_PASSWORD', json.dumps(rendered))
            docker_calls = docker_log.read_text(encoding='utf-8').splitlines()
            up_calls = [ln for ln in docker_calls if ' up -d --wait' in ln]
            self.assertEqual(len(up_calls), 1)
            self.assertNotIn('postgres', up_calls[0].split(' up -d --wait', 1)[1])
            self.assertEqual(_probe_log_lines(psql_log, 'pair'), ['control|postgres', 'app|a'])

            # Codex R33 P2-3: dry-run rejects invalid PUBLISH_TX ('{}') with INVALID_PUBLISH_RECORD
            # without mutating PUBLISH_TX or the live generation.
            pub_tx_path = write_secret(sec_root / sm.PUBLISH_TX, '{}')
            before_files = {
                p.name: p.read_bytes()
                for p in sec_root.iterdir()
                if p.is_file()
            }
            for dry_exe, dry_tail in (
                (sys.executable, [
                    '-I', '-B', str(SECRETS_MGR_PY),
                    '--non-interactive', '-p', 'extproj', '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={tmp / "base.json"}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--dry-run',
                ]),
                (str(SCRIPT), [
                    '--non-interactive', '--set', 'deployment.project_name=extproj', '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={tmp / "base.json"}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--dry-run',
                ]),
            ):
                dry_bad = subprocess.run(
                    [dry_exe, *dry_tail],
                    cwd=str(STAGE),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(dry_bad.returncode, 2, dry_bad.stderr)
                self.assertEqual(json.loads(dry_bad.stderr)['error']['code'], 'INVALID_PUBLISH_RECORD')
                self.assertTrue(pub_tx_path.is_file())
                self.assertEqual(
                    {p.name: p.read_bytes() for p in sec_root.iterdir() if p.is_file()},
                    before_files,
                )

    def test_dl27_interrupted_first_external_publish_recoverable(self):
        values = dict(config(), **{'deployment.mode': 'megaui', 'database.external_prebuilt': False})
        plan = sm.external_plan(values, 'megaui')
        orig_atomic = sm.atomic_write
        with TemporaryDirectory() as temp:
            root = Path(temp) / 'alpha'
            calls = []

            def fail_second(path, text):
                calls.append(path)
                if len(calls) == 2:
                    raise InterruptedError()
                return orig_atomic(path, text)

            with patch.object(sm, 'atomic_write', side_effect=fail_second), self.assertRaises(InterruptedError):
                sm.prepare_external(root, values, False, False, verified=plan)
            self.assertEqual(list(root.glob('*.env')), [])
            env = sm.prepare_external(root, values, False, False, verified=plan)
            self.assertEqual(sm.read_env(root / 'megaui-next.env')['DATABASE_URL'], env['megaui-next']['DATABASE_URL'])
            self.assertFalse((root / sm.FIRST_PUBLISH_TX).exists())

        with TemporaryDirectory() as temp:
            root = Path(temp) / 'beta'
            sm.private_root(root, create=True)
            sm.atomic_write(root / 'rustfs.env', 'RUSTFS_ACCESS_KEY=keep-ak\nRUSTFS_SECRET_KEY=keep-sk\n')
            with self.assertRaises(sm.Refusal) as caught:
                sm.prepare_external(root, values, False, False, verified=plan)
            self.assertEqual(caught.exception.code, 'UNMANAGED_VOLUME')
            sm.atomic_write(root / sm.FIRST_PUBLISH_TX, json.dumps({'mode': 'megaui', 'services': sorted(sm.external_env(plan, {}))}))
            with self.assertRaises(sm.Refusal) as caught:
                sm.prepare_external(root, values, True, False, verified=plan)
            self.assertEqual(caught.exception.code, 'UNMANAGED_VOLUME')
            env = sm.prepare_external(root, values, False, False, verified=plan)
            self.assertEqual(env['rustfs']['RUSTFS_ACCESS_KEY'], 'keep-ak')
            self.assertEqual(env['rustfs']['RUSTFS_SECRET_KEY'], 'keep-sk')
            self.assertFalse((root / sm.FIRST_PUBLISH_TX).exists())

    def test_dl27_sslmode_enum_and_unconditional_validation(self):
        spec = options_schema.OPTIONS['database.sslmode']
        self.assertEqual(spec['type'], 'enum')
        self.assertEqual(spec['choices'], ['disable', 'allow', 'prefer', 'require', 'verify-ca', 'verify-full'])
        state = options_schema.initial_state()
        with self.assertRaises(options_schema.ConfigError):
            options_schema.apply_value(state, 'database.sslmode', 'bogus', 'cli')
        with self.assertRaises(sm.Refusal) as caught:
            sm.with_sslmode(url('app', 'a'), 'bogus')
        self.assertEqual(caught.exception.code, 'INVALID_SSLMODE')
        values = dict(config(), **{'database.sslmode': 'bogus'})
        with self.assertRaises(sm.Refusal) as caught:
            sm.external_plan(values, 'megaui')
        self.assertEqual(caught.exception.code, 'INVALID_SSLMODE')

    def test_dl27_prepare_refuses_rotation_pending(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / 'alpha'
            sm.private_root(root, create=True)
            sm.atomic_write(root / sm.WAL, '{}')
            for mode_vals in ({'deployment.mode': 'storage-only'}, dict(config(), **{'deployment.mode': 'storage-only', 'database.mode': 'external'})):
                with self.assertRaises(sm.Refusal) as caught:
                    sm.prepare(root, mode_vals, False, 'postgres:5432', dry_run=True)
                self.assertEqual(caught.exception.code, 'ROTATION_PENDING')

    def test_dl27_standalone_cli_redacts_preview_outputs(self):
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            canary_app = 'postgresql://app:CANARY_APP_SECRET_99@pg.invalid/a?sslmode=require'
            canary_adm = 'postgresql://control:CANARY_ADM_SECRET_77@pg.invalid/postgres?sslmode=require'
            app_f = write_secret(tmp / 'app.dsn', canary_app)
            adm_f = write_secret(tmp / 'adm.dsn', canary_adm)
            deploy_dir = tmp / 'fresh-deploy'
            env = {
                'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            for flag in ('--print-config', '--dry-run'):
                run_env = env if flag == '--print-config' else {**env, 'PATH': f'{bindir}:/bin:/usr/bin'}
                proc = subprocess.run(
                    [
                        sys.executable, '-I', '-B', str(SECRETS_MGR_PY),
                        '--non-interactive', '-p', 'extproj', '--mode', 'storage-only',
                        '--set', 'database.mode=external',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                        flag,
                    ],
                    cwd=str(_storage_cwd(tmp, None)),
                    env=run_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn('CANARY_APP_SECRET_99', proc.stdout)
                self.assertNotIn('CANARY_ADM_SECRET_77', proc.stdout)
                self.assertNotIn(canary_app, proc.stdout)
                self.assertNotIn(canary_adm, proc.stdout)
                doc = json.loads(proc.stdout)
                self.assertEqual(doc['values']['database.external_mega2_url'], '<redacted>')
                self.assertEqual(doc['values']['database.external_admin_url'], '<redacted>')
                self.assertFalse(deploy_dir.exists())

    def test_dl27_staged_validation_failure_preserves_state_and_allows_retry(self):
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            fail_quiet = tmp / 'fail_quiet'
            fail_quiet.write_text('1', encoding='utf-8')
            base_model = {
                'services': {
                    'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'depends_on': {'postgres': {}, 'redis': {}},
                        'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2'},
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
            }
            (tmp / 'base.json').write_text(json.dumps(base_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--format" ]; then cat "' + str(tmp / 'base.json') + '"; exit 0; fi\n'
                '    if [ "$arg" = "--quiet" ] && [ -e "' + str(fail_quiet) + '" ]; then exit 1; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            app1 = write_secret(tmp / 'app1.dsn', url('app', 'a') + '&connect_timeout=5')
            app2 = write_secret(tmp / 'app2.dsn', 'postgresql://app:p%25%40%24@pg.invalid/a?sslmode=require&application_name=retry-ok')
            adm_f = write_secret(tmp / 'adm.dsn', url('control', 'postgres'))
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(tmp / 'deploy'),
            }

            # First install fails at `config --quiet`: live files and tx marker must not remain.
            failed = subprocess.run(
                [
                    sys.executable, '-I', '-B', str(SECRETS_MGR_PY),
                    '--non-interactive', '-p', 'extproj', '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={tmp / "base.json"}',
                    '--secret-file', f'database.external_mega2_url={app1}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ],
                cwd=str(STAGE),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(failed.returncode, 2, failed.stderr)
            self.assertEqual(json.loads(failed.stderr)['error']['code'], 'PROBE_FAILED')
            sec_root = tmp / 'deploy' / 'secrets' / 'extproj'
            self.assertEqual(list(sec_root.glob('*.env')), [])
            self.assertFalse((sec_root / sm.FIRST_PUBLISH_TX).exists())
            self.assertFalse((sec_root / sm.GENERATION_FILE).exists())
            self.assertFalse((sec_root / 'deploy-local.compose.yml').exists())

            # Corrected retry (different application_name) succeeds instead of raising ROTATION_REQUIRED.
            fail_quiet.unlink()
            retried = subprocess.run(
                [
                    sys.executable, '-I', '-B', str(SECRETS_MGR_PY),
                    '--non-interactive', '-p', 'extproj', '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={tmp / "base.json"}',
                    '--secret-file', f'database.external_mega2_url={app2}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ],
                cwd=str(STAGE),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(retried.returncode, 0, retried.stderr)
            self.assertIn('application_name=retry-ok', sm.read_env(sec_root / 'mega2.env')['MEGA_DATABASE__DB_URL'])

            # Reinstall failure at `config --quiet` must preserve previous live generation files.
            prev_env = (sec_root / 'mega2.env').read_bytes()
            prev_compose = (sec_root / 'deploy-local.compose.yml').read_bytes()
            prev_gen = (sec_root / sm.GENERATION_FILE).read_bytes()
            fail_quiet.write_text('1', encoding='utf-8')
            reinstall_fail = subprocess.run(
                [
                    sys.executable, '-I', '-B', str(SECRETS_MGR_PY),
                    '--non-interactive', '-p', 'extproj', '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={tmp / "base.json"}',
                    '--secret-file', f'database.external_mega2_url={app2}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ],
                cwd=str(STAGE),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(reinstall_fail.returncode, 2, reinstall_fail.stderr)
            self.assertEqual((sec_root / 'mega2.env').read_bytes(), prev_env)
            self.assertEqual((sec_root / 'deploy-local.compose.yml').read_bytes(), prev_compose)
            self.assertEqual((sec_root / sm.GENERATION_FILE).read_bytes(), prev_gen)

    def test_dl27_existing_website_db_probes_init_and_migrator(self):
        base = dict(config(), **{'deployment.mode': 'megaui', 'database.external_prebuilt': False})
        for failing_dsn in (url('init', 'postgres'), url('migrate', 'web')):
            def reject_one(dsn, db, sql, params=(), target=failing_dsn):
                if dsn == target:
                    raise sm.Refusal('AUTH_REJECTED')
                return [{'current_database': db}]

            with patch.object(sm, 'pg_read', side_effect=catalog_pg_read(reject_one, extra_controls=('migrate', 'engine'))):
                with self.assertRaises(sm.Refusal) as caught:
                    sm.verify_external(base)
                self.assertEqual(caught.exception.code, 'AUTH_REJECTED')

        seen = []

        def all_ok(dsn, db, sql, params=()):
            seen.append((dsn, db))
            return [{'current_database': db}]

        with patch.object(sm, 'pg_read', side_effect=catalog_pg_read(all_ok, extra_controls=('migrate', 'engine'))):
            plan = sm.verify_external(base)
        self.assertFalse(plan['prebuilt'])
        self.assertIn((url('init', 'postgres'), 'postgres'), seen)
        self.assertIn((url('migrate', 'web'), 'web'), seen)

        prebuilt_vals = dict(base, **{'database.external_prebuilt': True})
        del prebuilt_vals['database.external_db_init_admin_url']
        seen_prebuilt = []

        def prebuilt_ok(dsn, db, sql, params=()):
            seen_prebuilt.append(dsn)
            return [{'current_database': db}]

        with patch.object(sm, 'pg_read', side_effect=catalog_pg_read(prebuilt_ok, extra_controls=('engine',))):
            sm.verify_external(prebuilt_vals)
        self.assertNotIn(url('init', 'postgres'), seen_prebuilt)
        self.assertNotIn(url('migrate', 'web'), seen_prebuilt)

    def test_dl27_external_mode_disables_local_postgres_port_reservation(self):
        ext_state = options_schema.load_state(
            cli_values={
                'deployment.platform': 'linux',
                'deployment.mode': 'storage-only',
                'database.mode': 'external',
                'database.external_admin_url': url('control', 'postgres'),
                'ports.redis': 15433,
            },
            environ={},
        )
        bindings = {b['key']: b for b in options_schema.resolve_port_bindings(ext_state)}
        self.assertFalse(bindings['ports.postgres']['active'])
        self.assertTrue(bindings['ports.redis']['active'])
        self.assertEqual(bindings['ports.redis']['host_port'], 15433)

        with self.assertRaises(options_schema.ConfigError) as err:
            options_schema.load_state(
                cli_values={
                    'deployment.platform': 'linux',
                    'deployment.mode': 'storage-only',
                    'database.mode': 'local',
                    'ports.redis': 15433,
                },
                environ={},
            )
        self.assertEqual(err.exception.code, 'PORT_CONFLICT')

    def test_dl27_retained_mounts_evaluates_effective_external_graph(self):
        ext_values = dict(config(), **{'deployment.mode': 'storage-only', 'database.mode': 'external'})
        model_unused_pg = {
            'services': {
                'postgres': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
                'redis': {},
                'rustfs': {},
                'rustfs-init': {},
                'mega2': {'volumes': [{'type': 'volume', 'source': 'mega2-data', 'target': '/var/lib/mega2'}]},
            },
            'volumes': {
                'mega2-postgres': {'external': True, 'name': 'unused_pg'},
                'mega2-data': {},
            },
        }
        self.assertFalse(sm.retained_mounts(model_unused_pg, ext_values))
        with patch.object(sm, 'inspect_volumes', return_value=False):
            self.assertFalse(sm.inspect_model_storage('extproj', model_unused_pg, ext_values))
        ext_plan = sm.external_plan(ext_values, 'storage-only')
        with TemporaryDirectory() as temp:
            root = Path(temp) / 'extproj'
            env = sm.prepare_external(root, ext_values, sm.retained_mounts(model_unused_pg, ext_values), True, verified=ext_plan)
            self.assertIn('mega2', env)

        # Active service storage protections remain enforced.
        model_active_ext = {
            'services': {
                'postgres': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
                'mega2': {'volumes': [{'type': 'volume', 'source': 'mega2-data', 'target': '/var/lib/mega2'}]},
            },
            'volumes': {
                'mega2-postgres': {'external': True, 'name': 'unused_pg'},
                'mega2-data': {'external': True, 'name': 'keep_data'},
            },
        }
        self.assertTrue(sm.retained_mounts(model_active_ext, ext_values))
        with TemporaryDirectory() as temp:
            root = Path(temp) / 'extproj2'
            with self.assertRaises(sm.Refusal) as caught:
                sm.prepare_external(root, ext_values, sm.retained_mounts(model_active_ext, ext_values), True, verified=ext_plan)
            self.assertEqual(caught.exception.code, 'UNMANAGED_VOLUME')

        # Codex R27 P1: active megaui-next non-empty bind refuses UNMANAGED_VOLUME in megaui mode,
        # while remaining ignored when megaui-next is excluded in storage-only mode.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            nonempty_web = tmp / 'web-data'
            nonempty_web.mkdir()
            (nonempty_web / 'state.txt').write_text('existing', encoding='utf-8')
            web_model = {
                'services': {
                    k: ({'volumes': [{'type': 'bind', 'source': str(nonempty_web), 'target': '/app/data'}]} if k == 'megaui-next' else {})
                    for k in ('redis', 'rustfs', 'rustfs-init', 'mega2', 'megaui-next', 'megaui-collab')
                }
            }
            mu_values = dict(config(), **{'deployment.mode': 'megaui', 'database.mode': 'external', 'database.external_prebuilt': True})
            so_values = dict(config(), **{'deployment.mode': 'storage-only', 'database.mode': 'external', 'database.external_prebuilt': True})
            mu_plan = sm.external_plan(mu_values, 'megaui')
            with patch.object(sm, 'inspect_volumes', return_value=False):
                self.assertTrue(sm.retained_mounts(web_model, mu_values))
                self.assertTrue(sm.inspect_model_storage('extproj', web_model, mu_values))
                self.assertFalse(sm.retained_mounts(web_model, so_values))
                self.assertFalse(sm.inspect_model_storage('extproj', web_model, so_values))
            with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                sm.prepare_external(tmp / 'muproj', mu_values, sm.retained_mounts(web_model, mu_values), True, verified=mu_plan)
            env_so = sm.prepare_external(tmp / 'soproj', so_values, sm.retained_mounts(web_model, so_values), True, verified=ext_plan)
            self.assertIn('mega2', env_so)
            self.assertNotIn('megaui-next', env_so)

    def test_dl27_persisted_and_prior_state_reload_external_mode(self):
        state = options_schema.load_state(
            cli_values={
                'deployment.platform': 'linux',
                'deployment.mode': 'storage-only',
                'database.mode': 'external',
                'database.external_admin_url': url('control', 'postgres'),
                'database.external_mega2_url': url('app', 'a'),
            },
            environ={},
        )
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            saved_path = tmp / 'deploy-state.json'
            options_schema.save_state(state, saved_path, environ={})
            saved_doc = json.loads(saved_path.read_text(encoding='utf-8'))
            self.assertEqual(saved_doc['values']['database.mode'], 'external')
            self.assertNotIn('database.external_admin_url', saved_doc['values'])

            # Persisted/prior state loading in compose_gen succeeds without secret DSNs.
            reloaded = compose_gen.load_state_document(saved_path)
            self.assertEqual(reloaded['values']['database.mode'], 'external')

            prior_doc_path = tmp / 'prior-state.json'
            prior_doc = options_schema.state_document(state, redact=True)
            prior_doc['values']['deployment.platform'] = 'macos'
            prior_doc['value_states']['deployment.platform'] = 'auto'
            prior_doc['provenance']['deployment.platform'] = 'default'
            prior_doc_path.write_text(json.dumps(prior_doc), encoding='utf-8')
            base_cfg = {'services': {'mega2': {'image': 'mega2:1', 'network_mode': 'host'}}, 'networks': {'default': {}}}
            prior_loaded = compose_gen.load_state_document(prior_doc_path)
            prepared_prior = compose_gen._prepare_prior_state(prior_loaded, base_cfg, run_derive=True)
            self.assertEqual(prepared_prior['values']['deployment.platform'], 'linux')
            self.assertEqual(prepared_prior['values']['database.mode'], 'external')

            # Live schema load without admin secret still fails closed.
            with self.assertRaises(options_schema.ConfigError) as err:
                options_schema.load_state(saved_path=saved_path, environ={})
            self.assertEqual(err.exception.code, 'EXTERNAL_PG_MISSING_ADMIN_URL')

    def test_dl27_retained_partial_external_credentials_refused_both_modes(self):
        cfg = config()
        storage_plan = sm.external_plan(cfg, 'storage-only')
        megaui_plan = sm.external_plan(dict(cfg, **{'database.external_prebuilt': False}), 'megaui')

        # 1. Storage-only with only rustfs.env and retained storage (no mega2.env, no .generation.json, no tx marker).
        with TemporaryDirectory() as temp:
            root = Path(temp) / 'beta'
            sm.private_root(root, create=True)
            sm.atomic_write(root / 'rustfs.env', 'RUSTFS_ACCESS_KEY=keep-ak\nRUSTFS_SECRET_KEY=keep-sk\n')
            for dry in (True, False):
                with self.assertRaises(sm.Refusal) as caught:
                    sm.prepare_external(root, cfg, True, dry, verified=storage_plan)
                self.assertEqual(caught.exception.code, 'UNMANAGED_VOLUME')

        # 2. Storage-only with all 3 env files but missing .generation.json.
        with TemporaryDirectory() as temp:
            root = Path(temp) / 'beta_nogen'
            sm.private_root(root, create=True)
            env_s = sm.external_env(storage_plan, {})
            for svc, data in env_s.items():
                sm.atomic_write(root / f'{svc}.env', ''.join(f'{k}={v}\n' for k, v in sorted(data.items())))
            with self.assertRaises(sm.Refusal) as caught:
                sm.prepare_external(root, cfg, True, True, verified=storage_plan)
            self.assertEqual(caught.exception.code, 'UNMANAGED_VOLUME')

        # 3. Storage-only with .generation.json complete=True, but mega2.env missing MEGA_DATABASE__DB_URL or mismatched DSN.
        with TemporaryDirectory() as temp:
            root = Path(temp) / 'beta_nodsn'
            env_s = sm.external_env(storage_plan, {})
            sm.publish(root, env_s)
            sm.atomic_write(root / 'mega2.env', 'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID=' + env_s['rustfs']['RUSTFS_ACCESS_KEY'] + '\n')
            with self.assertRaises(sm.Refusal) as caught:
                sm.prepare_external(root, cfg, True, True, verified=storage_plan)
            self.assertEqual(caught.exception.code, 'UNMANAGED_VOLUME')

            sm.publish(root, env_s)
            other_cfg = dict(
                cfg,
                **{
                    'database.external_mega2_url': url('app', 'other_db'),
                    'database.external_mega2_migrator_url': url('engine', 'other_db'),
                },
            )
            other_plan = sm.external_plan(other_cfg, 'storage-only')
            with self.assertRaises(sm.Refusal) as caught:
                sm.prepare_external(root, other_cfg, True, True, verified=other_plan)
            self.assertEqual(caught.exception.code, 'ROTATION_REQUIRED')

        # 4. Megaui with only megaui-next.env (supplies all 6 required keys) and retained storage.
        with TemporaryDirectory() as temp:
            root = Path(temp) / 'web_only'
            sm.private_root(root, create=True)
            env_m = sm.external_env(megaui_plan, {})
            sm.atomic_write(root / 'megaui-next.env', ''.join(f'{k}={v}\n' for k, v in sorted(env_m['megaui-next'].items())))
            with self.assertRaises(sm.Refusal) as caught:
                sm.prepare_external(root, cfg, True, True, verified=megaui_plan)
            self.assertEqual(caught.exception.code, 'UNMANAGED_VOLUME')

        # 5. Megaui (non-prebuilt) missing website-db-init.env (both real 6-file generation and forged 5-file generation).
        with TemporaryDirectory() as temp:
            root = Path(temp) / 'web_missing_init'
            env_m = sm.external_env(megaui_plan, {})
            sm.publish(root, env_m)
            (root / 'website-db-init.env').unlink()
            with self.assertRaises(sm.Refusal) as caught:
                sm.prepare_external(root, cfg, True, True, verified=megaui_plan)
            self.assertEqual(caught.exception.code, 'UNMANAGED_VOLUME')

            gen_doc = {'version': 1, 'complete': True, 'files': ['mega2.env', 'megaui-collab.env', 'megaui-next.env', 'rustfs-init.env', 'rustfs.env']}
            sm.atomic_write(root / sm.GENERATION_FILE, json.dumps(gen_doc) + '\n')
            with self.assertRaises(sm.Refusal) as caught:
                sm.prepare_external(root, cfg, True, True, verified=megaui_plan)
            self.assertEqual(caught.exception.code, 'UNMANAGED_VOLUME')

        # 6. Complete storage-only generation upgrading cleanly to megaui preserves RustFS and mega2 DSN guards.
        with TemporaryDirectory() as temp:
            root = Path(temp) / 'upgrade_ok'
            env_s = sm.external_env(storage_plan, {})
            sm.publish(root, env_s)
            upgraded = sm.prepare_external(root, cfg, True, True, verified=megaui_plan)
            self.assertEqual(upgraded['rustfs'], env_s['rustfs'])
            self.assertEqual(upgraded['megaui-next']['DATABASE_URL'], url('web', 'web'))

    def test_dl27_cli_rejects_mismatched_compose_services_before_publication_and_up(self):
        storage_only_model = {
            'services': {
                'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {
                    'image': 'mega2:1',
                    'depends_on': {'postgres': {}, 'redis': {}},
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2'},
                },
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
        }
        prebuilt_megaui_model = {
            'services': {
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'mega2:1'},
                'megaui-next': {'image': 'megaui:1'},
                'megaui-collab': {'image': 'collab:1'},
            },
            'volumes': {'mega2-data': {}},
        }
        compose_gen.validate_mode_services(storage_only_model, 'storage-only', external=True, prebuilt=False)
        with self.assertRaises(sm.Refusal) as caught:
            compose_gen.validate_mode_services(storage_only_model, 'megaui', external=True, prebuilt=False)
        self.assertEqual(caught.exception.code, 'INVALID_COMPOSE_MODEL')
        with self.assertRaises(sm.Refusal) as caught:
            compose_gen.validate_mode_services(prebuilt_megaui_model, 'megaui', external=True, prebuilt=False)
        self.assertEqual(caught.exception.code, 'INVALID_COMPOSE_MODEL')
        compose_gen.validate_mode_services(prebuilt_megaui_model, 'megaui', external=True, prebuilt=True)

        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            docker_log = tmp / 'docker.log'
            (tmp / 'storage.json').write_text(json.dumps(storage_only_model), encoding='utf-8')
            (tmp / 'prebuilt-web.json').write_text(json.dumps(prebuilt_megaui_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""\n'
                '  farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            cfg = config()
            sec_args = []
            for key, val in cfg.items():
                short = key.split('database.external_', 1)[1]
                sf = write_secret(tmp / f'{short}.dsn', val)
                sec_args.extend(['--secret-file', f'{key}={sf}'])
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(tmp / 'deploy'),
            }

            for bad_compose in (tmp / 'storage.json', tmp / 'prebuilt-web.json'):
                proc = subprocess.run(
                    [
                        sys.executable, '-I', '-B', str(SECRETS_MGR_PY),
                        '--non-interactive', '-p', 'extproj', '--mode', 'megaui',
                        '--set', 'database.mode=external',
                        '--set', 'database.external_prebuilt=false',
                        '--set', f'compose.file={bad_compose}',
                        *sec_args,
                    ],
                    cwd=str(STAGE),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertEqual(json.loads(proc.stderr)['error']['code'], 'INVALID_COMPOSE_MODEL')
                sec_root = tmp / 'deploy' / 'secrets' / 'extproj'
                self.assertEqual(list(sec_root.glob('*.env')), [])
                self.assertFalse((sec_root / sm.GENERATION_FILE).exists())
                self.assertFalse((sec_root / 'deploy-local.compose.yml').exists())
                self.assertFalse((sec_root / sm.FIRST_PUBLISH_TX).exists())
                self.assertFalse((sec_root / sm.PUBLISH_TX).exists())
                docker_calls = docker_log.read_text(encoding='utf-8').splitlines() if docker_log.exists() else []
                self.assertEqual([ln for ln in docker_calls if ' up ' in ln], [])

    def test_dl27_external_volume_discovery_excludes_only_inactive_postgres(self):
        ext_values = dict(config(), **{'deployment.mode': 'storage-only', 'database.mode': 'external'})
        model_unused_pg = {
            'services': {
                'postgres': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
                'redis': {},
                'rustfs': {'volumes': [{'type': 'volume', 'source': 'mega2-rustfs', 'target': '/data'}]},
                'rustfs-init': {},
                'mega2': {'volumes': [{'type': 'volume', 'source': 'mega2-data', 'target': '/var/lib/mega2'}]},
            },
            'volumes': {
                'mega2-postgres': {},
                'mega2-rustfs': {},
                'mega2-data': {},
            },
        }

        def make_quiet(names_out, labels_out):
            def _q(cmd, payload='', env=None):
                if '--format' in cmd:
                    return names_out
                if '-q' in cmd:
                    return labels_out
                return ''
            return _q

        # Inactive PG volume present by name (and empty or matching PG label) does not trigger UNMANAGED_VOLUME.
        for label_out in ('', 'extproj_mega2-postgres\n'):
            with patch.object(sm, 'quiet', side_effect=make_quiet('extproj_mega2-postgres\n', label_out)):
                self.assertFalse(sm.inspect_model_storage('extproj', model_unused_pg, ext_values))

        # Unknown labeled project volume or active rustfs/data volume still triggers True.
        with patch.object(sm, 'quiet', side_effect=make_quiet('', 'extproj_unknown\n')):
            self.assertTrue(sm.inspect_model_storage('extproj', model_unused_pg, ext_values))
        with patch.object(sm, 'quiet', side_effect=make_quiet('extproj_mega2-rustfs\n', '')):
            self.assertTrue(sm.inspect_model_storage('extproj', model_unused_pg, ext_values))

        # Active mega2-postgres mount on a non-postgres service is NOT excluded.
        model_active_pg = {
            'services': {
                'mega2': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/mega2'}]},
            },
            'volumes': {'mega2-postgres': {}},
        }
        with patch.object(sm, 'quiet', side_effect=make_quiet('extproj_mega2-postgres\n', '')):
            self.assertTrue(sm.inspect_model_storage('extproj', model_active_pg, ext_values))

        # Physical volume alias collision: RustFS mounts 'mega2-rustfs' whose physical name
        # aliases 'extproj_mega2-postgres'. Active physical identity must NEVER be excluded.
        model_alias_pg = {
            'services': {
                'postgres': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
                'redis': {},
                'rustfs': {'volumes': [{'type': 'volume', 'source': 'mega2-rustfs', 'target': '/data'}]},
                'rustfs-init': {},
                'mega2': {'volumes': [{'type': 'volume', 'source': 'mega2-data', 'target': '/var/lib/mega2'}]},
            },
            'volumes': {
                'mega2-postgres': {},
                'mega2-rustfs': {'name': 'extproj_mega2-postgres'},
                'mega2-data': {},
            },
        }
        for label_out in ('', 'extproj_mega2-postgres\n'):
            with patch.object(sm, 'quiet', side_effect=make_quiet('extproj_mega2-postgres\n', label_out)):
                self.assertTrue(sm.inspect_model_storage('extproj', model_alias_pg, ext_values))

        # Ambiguous shared-volume ownership must be refused before publication.
        with self.assertRaises(sm.Refusal) as caught:
            sm._validate_external_volume_ownership('extproj', model_alias_pg, excluded_services=('postgres',))
        self.assertEqual(caught.exception.code, 'AMBIGUOUS_VOLUME_OWNERSHIP')
        ext_plan = sm.external_plan(ext_values, 'storage-only')
        with self.assertRaises(sm.Refusal) as caught_render:
            compose_gen.external_compose(model_alias_pg, Path('/tmp/extproj'), ext_plan, sm.external_env(ext_plan, {}))
        self.assertEqual(caught_render.exception.code, 'AMBIGUOUS_VOLUME_OWNERSHIP')

    def test_dl27_durable_publication_recovery_across_crash_before_compose_commit(self):
        storage_model = {
            'services': {
                'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                'rustfs-init': {'image': 'rustfs:1'},
                **upgrade_jobs(),
                'mega2': {'image': 'mega2:1', 'depends_on': {'postgres': {}, 'redis': {}},
                          'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2'}},
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
        }
        megaui_model = {
            'services': {
                **storage_model['services'],
                'website-db-init': {'command': ['/bin/sh', '-ec', legacy_website_db_init_node_wrapper()]},
                'megaui-collab': {'image': 'collab:1'},
                'megaui-next': {'image': 'megaui:1', 'depends_on': ['website-db-init', 'mega2']},
            },
            'volumes': storage_model['volumes'],
        }
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            docker_log = tmp / 'docker.log'
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            (tmp / 'megaui.json').write_text(json.dumps(megaui_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""\n'
                '  farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            cfg = config()
            sec_args = []
            for key, val in cfg.items():
                short = key.split('database.external_', 1)[1]
                sf = write_secret(tmp / f'{short}.dsn', val)
                sec_args.extend(['--secret-file', f'{key}={sf}'])
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(tmp / 'deploy'),
            }
            sec_root = tmp / 'deploy' / 'secrets' / 'extproj'
            crash_runner = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'orig_atomic = sm.atomic_write\n'
                'target_compose = pathlib.Path(sys.argv[2])\n'
                'def crash_before_compose(path, text):\n'
                '    if pathlib.Path(path) == target_compose:\n'
                '        os._exit(99)\n'
                '    return orig_atomic(path, text)\n'
                'sm.atomic_write = crash_before_compose\n'
                'sm.cli(sys.argv[3:])\n'
            )

            # 1. Crash during first install after sync_dir(root) and before live Compose atomic_write.
            first_args = [
                '--non-interactive', '-p', 'extproj', '--mode', 'storage-only',
                '--set', 'database.mode=external',
                '--set', f'compose.file={tmp / "storage.json"}',
                *sec_args[:4],
            ]
            crashed = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_runner, str(STAGE), str(sec_root / 'deploy-local.compose.yml'), *first_args],
                cwd=str(STAGE),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(crashed.returncode, 99, crashed.stderr)
            self.assertTrue((sec_root / sm.PUBLISH_TX).exists())
            self.assertTrue((sec_root / sm.FIRST_PUBLISH_TX).exists())
            self.assertFalse((sec_root / 'deploy-local.compose.yml').exists())
            self.assertIs(sm._read_generation(sec_root)['complete'], False)
            self.assertEqual([ln for ln in docker_log.read_text(encoding='utf-8').splitlines() if ' up ' in ln], [])

            # Recovery run reconciles under install.lock and completes first install cleanly.
            resumed = subprocess.run(
                [sys.executable, '-I', '-B', str(SECRETS_MGR_PY), *first_args],
                cwd=str(STAGE),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            self.assertFalse((sec_root / sm.PUBLISH_TX).exists())
            self.assertFalse((sec_root / sm.FIRST_PUBLISH_TX).exists())
            self.assertTrue((sec_root / 'deploy-local.compose.yml').exists())
            self.assertIs(sm._read_generation(sec_root)['complete'], True)
            prior_compose = (sec_root / 'deploy-local.compose.yml').read_text(encoding='utf-8')
            prior_rustfs = sm.read_env(sec_root / 'rustfs.env')

            # 2. Crash during reinstall/upgrade after sync_dir(root) and before live Compose atomic_write.
            upgrade_args = [
                '--non-interactive', '-p', 'extproj', '--mode', 'megaui',
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=false',
                '--set', f'compose.file={tmp / "megaui.json"}',
                *sec_args,
            ]
            crashed2 = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_runner, str(STAGE), str(sec_root / 'deploy-local.compose.yml'), *upgrade_args],
                cwd=str(STAGE),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(crashed2.returncode, 99, crashed2.stderr)
            self.assertTrue((sec_root / sm.PUBLISH_TX).exists())
            self.assertIs(sm._read_generation(sec_root)['complete'], False)
            self.assertEqual((sec_root / 'deploy-local.compose.yml').read_text(encoding='utf-8'), prior_compose)

            # Recovery run restores prior snapshot under lock, preserves RustFS keys, and completes upgrade.
            resumed2 = subprocess.run(
                [sys.executable, '-I', '-B', str(SECRETS_MGR_PY), *upgrade_args],
                cwd=str(STAGE),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(resumed2.returncode, 0, resumed2.stderr)
            self.assertFalse((sec_root / sm.PUBLISH_TX).exists())
            self.assertIs(sm._read_generation(sec_root)['complete'], True)
            self.assertEqual(sm.read_env(sec_root / 'rustfs.env'), prior_rustfs)
            upgraded_compose = json.loads((sec_root / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
            self.assertIn('megaui-next', upgraded_compose['services'])
            self.assertIn('website-db-init', upgraded_compose['services'])
            self.assertNotIn('mega2_local_password', json.dumps(upgraded_compose))
            self.assertNotIn('POSTGRES_PASSWORD', json.dumps(upgraded_compose))

    def test_dl27_missing_psql_binary_refuses_fail_closed_with_psql_not_found(self):
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            empty_bin = tmp / 'empty-bin'
            empty_bin.mkdir()
            with patch.dict(os.environ, {'PATH': str(empty_bin)}):
                with self.assertRaises(sm.Refusal) as caught:
                    sm.quiet(['psql', '-X'])
                self.assertEqual(caught.exception.code, 'PSQL_NOT_FOUND')

                with self.assertRaises(sm.Refusal) as caught2:
                    sm.verify_external(dict(config(), **{'deployment.mode': 'storage-only'}))
                self.assertEqual(caught2.exception.code, 'PSQL_NOT_FOUND')

            app_f = write_secret(tmp / 'app.dsn', url('app', 'a'))
            adm_f = write_secret(tmp / 'adm.dsn', url('control', 'postgres'))
            deploy_dir = tmp / 'deploy'
            proc = subprocess.run(
                [
                    sys.executable, '-I', '-B', str(SECRETS_MGR_PY),
                    '--non-interactive', '-p', 'extproj', '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ],
                cwd=str(STAGE),
                env={
                    'PATH': str(empty_bin),
                    'HOME': str(tmp),
                    'TMPDIR': str(tmp),
                    'MEGA2_DEPLOY_DIR': str(deploy_dir),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2, proc.stderr)
            err_doc = json.loads(proc.stderr)['error']
            self.assertEqual(err_doc['code'], 'PSQL_NOT_FOUND')
            self.assertIn('psql', err_doc['message'].lower())
            self.assertFalse(deploy_dir.exists())

    def test_dl27_external_compose_prunes_only_removed_service_volumes(self):
        ext_values = dict(config(), **{'deployment.mode': 'storage-only', 'database.mode': 'external'})
        plan = sm.external_plan(ext_values, 'storage-only')
        env = sm.external_env(plan, {})

        # Surviving service (mega2) mounting mega2-postgres keeps top-level declaration.
        model_active_pg = {
            'services': {
                'postgres': {},
                'redis': {},
                'rustfs': {},
                'rustfs-init': {},
                'mega2': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/mega2'}]},
            },
            'volumes': {'mega2-postgres': {}},
        }
        compose_gen.validate_mode_services(model_active_pg, 'storage-only', external=True, prebuilt=False)
        rendered_active = compose_gen.external_compose(model_active_pg, Path('/tmp/extproj'), plan, env)
        self.assertIn('mega2-postgres', rendered_active.get('volumes', {}))
        self.assertNotIn('postgres', rendered_active['services'])

        # Custom volume exclusive to removed postgres service IS pruned, while mega2-data stays.
        model_custom_pg_vol = {
            'services': {
                'postgres': {'volumes': [{'type': 'volume', 'source': 'custom-pg-data', 'target': '/var/lib/postgresql'}]},
                'redis': {},
                'rustfs': {},
                'rustfs-init': {},
                'mega2': {'volumes': [{'type': 'volume', 'source': 'mega2-data', 'target': '/var/lib/mega2'}]},
            },
            'volumes': {'custom-pg-data': {}, 'mega2-data': {}},
        }
        rendered_custom = compose_gen.external_compose(model_custom_pg_vol, Path('/tmp/extproj'), plan, env)
        self.assertNotIn('custom-pg-data', rendered_custom.get('volumes', {}))
        self.assertIn('mega2-data', rendered_custom.get('volumes', {}))

        # Shared mount between removed postgres and surviving mega2 is refused.
        model_shared_pg = {
            'services': {
                'postgres': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
                'redis': {},
                'rustfs': {},
                'rustfs-init': {},
                'mega2': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/mega2'}]},
            },
            'volumes': {'mega2-postgres': {}},
        }
        with self.assertRaises(sm.Refusal) as caught:
            compose_gen.external_compose(model_shared_pg, Path('/tmp/extproj'), plan, env)
        self.assertEqual(caught.exception.code, 'AMBIGUOUS_VOLUME_OWNERSHIP')

    def test_dl27_failed_rollback_preserves_journal_and_incomplete_generation(self):
        storage_model = {
            'services': {
                'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                'rustfs-init': {'image': 'rustfs:1'},
                **upgrade_jobs(),
                'mega2': {'image': 'mega2:1', 'depends_on': {'postgres': {}, 'redis': {}},
                          'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2'}},
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
        }
        megaui_model = {
            'services': {
                **storage_model['services'],
                'website-db-init': {'command': ['/bin/sh', '-ec', legacy_website_db_init_node_wrapper()]},
                'megaui-collab': {'image': 'collab:1'},
                'megaui-next': {'image': 'megaui:1', 'depends_on': ['website-db-init', 'mega2']},
            },
            'volumes': storage_model['volumes'],
        }
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            (tmp / 'megaui.json').write_text(json.dumps(megaui_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""\n'
                '  farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            cfg = config()
            sec_args = []
            for key, val in cfg.items():
                short = key.split('database.external_', 1)[1]
                sf = write_secret(tmp / f'{short}.dsn', val)
                sec_args.extend(['--secret-file', f'{key}={sf}'])
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(tmp / 'deploy'),
            }
            sec_root = tmp / 'deploy' / 'secrets' / 'extproj'
            first_args = [
                '--non-interactive', '-p', 'extproj', '--mode', 'storage-only',
                '--set', 'database.mode=external',
                '--set', f'compose.file={tmp / "storage.json"}',
                *sec_args[:4],
            ]
            init_proc = subprocess.run(
                [sys.executable, '-I', '-B', str(SECRETS_MGR_PY), *first_args],
                cwd=str(STAGE),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(init_proc.returncode, 0, init_proc.stderr)
            prior_compose = (sec_root / 'deploy-local.compose.yml').read_text(encoding='utf-8')
            prior_rustfs = sm.read_env(sec_root / 'rustfs.env')

            # Crash AFTER live Compose overwrite and BEFORE marking .generation.json complete.
            crash_after_compose = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'orig_atomic = sm.atomic_write\n'
                'target_gen = pathlib.Path(sys.argv[2])\n'
                'saw_compose = False\n'
                'target_compose = target_gen.parent / "deploy-local.compose.yml"\n'
                'def crash_before_complete(path, text):\n'
                '    global saw_compose\n'
                '    p = pathlib.Path(path)\n'
                '    if p == target_compose:\n'
                '        saw_compose = True\n'
                '    elif p == target_gen and saw_compose:\n'
                '        os._exit(99)\n'
                '    return orig_atomic(path, text)\n'
                'sm.atomic_write = crash_before_complete\n'
                'sm.cli(sys.argv[3:])\n'
            )
            upgrade_args = [
                '--non-interactive', '-p', 'extproj', '--mode', 'megaui',
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=false',
                '--set', f'compose.file={tmp / "megaui.json"}',
                *sec_args,
            ]
            crashed = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_after_compose, str(STAGE), str(sec_root / sm.GENERATION_FILE), *upgrade_args],
                cwd=str(STAGE),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(crashed.returncode, 99, crashed.stderr)
            self.assertTrue((sec_root / sm.PUBLISH_TX).exists())
            self.assertIs(sm._read_generation(sec_root)['complete'], False)
            new_compose = (sec_root / 'deploy-local.compose.yml').read_text(encoding='utf-8')
            self.assertNotEqual(new_compose, prior_compose)

            # 1) I/O failure when restoring live Compose during recovery must propagate and retain journal + incomplete marker.
            io_fail_runner = (
                'import pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'orig_atomic = sm.atomic_write\n'
                'target_compose = pathlib.Path(sys.argv[2])\n'
                'def fail_compose_restore(path, text):\n'
                '    if pathlib.Path(path) == target_compose:\n'
                '        raise OSError("disk I/O failure on compose restore")\n'
                '    return orig_atomic(path, text)\n'
                'sm.atomic_write = fail_compose_restore\n'
                'raise SystemExit(sm.main(sys.argv[3:]))\n'
            )
            io_failed = subprocess.run(
                [sys.executable, '-I', '-B', '-c', io_fail_runner, str(STAGE), str(sec_root / 'deploy-local.compose.yml'), *upgrade_args],
                cwd=str(STAGE),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(io_failed.returncode, 2, io_failed.stderr)
            self.assertTrue((sec_root / sm.PUBLISH_TX).exists())
            self.assertIs(sm._read_generation(sec_root)['complete'], False)
            self.assertEqual((sec_root / 'deploy-local.compose.yml').read_text(encoding='utf-8'), new_compose)

            # 2) Second crash mid-recovery (before live Compose restore) must NOT restore old complete marker alongside new Compose.
            second_crash_runner = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'orig_atomic = sm.atomic_write\n'
                'target_compose = pathlib.Path(sys.argv[2])\n'
                'def crash_during_compose_restore(path, text):\n'
                '    if pathlib.Path(path) == target_compose:\n'
                '        os._exit(98)\n'
                '    return orig_atomic(path, text)\n'
                'sm.atomic_write = crash_during_compose_restore\n'
                'sm.cli(sys.argv[3:])\n'
            )
            crashed_again = subprocess.run(
                [sys.executable, '-I', '-B', '-c', second_crash_runner, str(STAGE), str(sec_root / 'deploy-local.compose.yml'), *upgrade_args],
                cwd=str(STAGE),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(crashed_again.returncode, 98, crashed_again.stderr)
            self.assertTrue((sec_root / sm.PUBLISH_TX).exists())
            self.assertIs(sm._read_generation(sec_root)['complete'], False)
            self.assertEqual((sec_root / 'deploy-local.compose.yml').read_text(encoding='utf-8'), new_compose)

            # 3) Clean recovery run reconciles completely, restores prior RustFS keys, and finishes upgrade.
            resumed = subprocess.run(
                [sys.executable, '-I', '-B', str(SECRETS_MGR_PY), *upgrade_args],
                cwd=str(STAGE),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            self.assertFalse((sec_root / sm.PUBLISH_TX).exists())
            self.assertIs(sm._read_generation(sec_root)['complete'], True)
            self.assertEqual(sm.read_env(sec_root / 'rustfs.env'), prior_rustfs)
            upgraded_compose = json.loads((sec_root / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
            self.assertIn('megaui-next', upgraded_compose['services'])

    def test_dl27_local_wizard_keep_still_refuses_empty_root(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / 'empty-proj'
            with patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, '_project_has_containers', return_value=False):
                with self.assertRaises(sm.Refusal) as caught:
                    sm.wizard([str(root), 'storage-only', 'postgres:5432', 'keep', '', '', ''])
                self.assertEqual(caught.exception.code, 'UNMANAGED_VOLUME')

    def test_dl27_external_compose_strips_local_dsn_from_surviving_services(self):
        # Claude P1-1 (M6): rendered Compose service environments must exclude local PG passwords.
        vals = dict(config(), **{'deployment.mode': 'megaui', 'database.external_prebuilt': False})
        plan = sm.external_plan(vals, 'megaui')
        env = sm.external_env(plan, {})
        model = {
            'services': {
                'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {
                    'image': 'mega2:1',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2'},
                },
                'megaui-next': {
                    'image': 'megaui:1',
                    'environment': {'DATABASE_URL': 'postgres://mega2:mega2_local_password@postgres:5432/megaui'},
                },
                'megaui-collab': {'image': 'collab:1'},
                'website-db-init': {
                    'command': ['/bin/sh', '-ec', legacy_website_db_init_node_wrapper()],
                    'environment': {
                        'DATABASE_URL': 'postgres://mega2:mega2_local_password@postgres:5432/megaui',
                        'DATABASE_ADMIN_URL': 'postgres://mega2:mega2_local_password@postgres:5432/postgres',
                    },
                },
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
        }
        rendered = compose_gen.external_compose(model, Path('/tmp/extproj'), plan, env, project='extproj')
        dumped = json.dumps(rendered)
        self.assertNotIn('mega2_local_password', dumped)
        self.assertNotIn('POSTGRES_PASSWORD', dumped)
        self.assertNotIn('postgres:5432', dumped)

    def test_dl27_public_deploy_local_external_execution_and_wizard_guard(self):
        # Codex P1-1 + Claude P2-1: public ./deploy-local.sh must provision external mode or fail closed.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            psql_log = tmp / 'psql.log'
            docker_log = tmp / 'docker.log'
            fail_psql = tmp / 'fail_psql'
            fail_psql.write_text('1', encoding='utf-8')
            base_model = {
                'services': {
                    'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'depends_on': {'postgres': {}, 'redis': {}},
                        'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2'},
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
            }
            (tmp / 'base.json').write_text(json.dumps(base_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', log=psql_log, fail_file=fail_psql, log_style='pair')
            write_authority_docker_stub(bindir / 'docker')

            app_f = write_secret(tmp / 'app.dsn', url('app', 'a'))
            adm_f = write_secret(tmp / 'adm.dsn', url('control', 'postgres'))
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin:/usr/sbin',
                'MEGA2_LOCAL_AUTHORITY_DIR': str(tmp / 'local-authority'),
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }
            cmd = [
                str(SCRIPT),
                '--non-interactive',
                '--set', 'deployment.project_name=alpha',
                '--mode', 'storage-only',
                '--set', 'database.mode=external',
                '--set', f'compose.file={tmp / "base.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            # 1. Failing probe refuses on public ./deploy-local.sh instead of returning 0 no-op.
            bad = subprocess.run(cmd, cwd=str(STAGE), env=env, capture_output=True, text=True, check=False)
            self.assertEqual(bad.returncode, 2, bad.stderr)
            self.assertEqual(json.loads(bad.stderr)['error']['code'], 'EXTERNAL_PG_ADMIN_UNREACHABLE')
            self.assertFalse((deploy_dir / 'secrets' / 'alpha').exists())
            self.assertFalse((deploy_dir / 'deploy-state.json').exists())

            # 2. Without --non-interactive, public path also fails closed.
            no_ni = subprocess.run(
                [arg for arg in cmd if arg != '--non-interactive'],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(no_ni.returncode, 2, no_ni.stderr)
            self.assertEqual(json.loads(no_ni.stderr)['error']['code'], 'NON_INTERACTIVE_REQUIRED')
            self.assertFalse((deploy_dir / 'deploy-state.json').exists())

            # 3. With successful stubs, public ./deploy-local.sh renders filtered Compose, invokes up -d --wait,
            # and persists non-secret topology metadata (database.mode=external) without DSNs/secrets.
            fail_psql.unlink()
            ok = subprocess.run(cmd, cwd=str(STAGE), env=env, capture_output=True, text=True, check=False)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            sec_root = deploy_dir / 'secrets' / 'alpha'
            rendered = json.loads((sec_root / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
            self.assertNotIn('postgres', rendered['services'])
            self.assertNotIn('mega2-postgres', rendered.get('volumes', {}))
            self.assertNotIn('mega2_local_password', json.dumps(rendered))
            up_calls = [ln for ln in docker_log.read_text(encoding='utf-8').splitlines() if ' up -d --wait' in ln]
            self.assertEqual(len(up_calls), 1)
            self.assertIn('compose -p alpha -f ', up_calls[0])
            gen_doc = json.loads((sec_root / sm.GENERATION_FILE).read_text(encoding='utf-8'))
            self.assertEqual(gen_doc.get('database_mode'), 'external')
            state_path = deploy_dir / 'deploy-state.json'
            self.assertTrue(state_path.is_file())
            state_raw = state_path.read_text(encoding='utf-8')
            for forbidden in ('postgres://', 'postgresql://', 'p%40%24', 'external_mega2_url', 'external_admin_url'):
                self.assertNotIn(forbidden, state_raw)
            state_doc = json.loads(state_raw)
            self.assertEqual(state_doc['schema_version'], 1)
            self.assertEqual(state_doc['values']['database.mode'], 'external')
            self.assertEqual(state_doc['values']['deployment.project_name'], 'alpha')
            self.assertEqual(state_doc['values']['deployment.mode'], 'storage-only')

            # 4. Subsequent `config show` and wizard `apply_stack` on that SAME deploy_dir recognize database.mode=external.
            cfg_show = subprocess.run(
                [str(SCRIPT), 'config', 'show'],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(cfg_show.returncode, 0, cfg_show.stderr)
            shown_doc = json.loads(cfg_show.stdout)
            self.assertEqual(shown_doc['values']['database.mode'], 'external')
            self.assertEqual(shown_doc['values']['deployment.project_name'], 'alpha')
            self.assertEqual(shown_doc['values']['database.external_admin_url'], '<redacted>')
            before_wiz_files = {p.name: p.read_bytes() for p in sec_root.iterdir() if p.is_file()}
            lock_mtime_before = (sec_root / 'install.lock').stat().st_mtime_ns
            wiz_script = (
                f'set -euo pipefail\n'
                f'export PATH="{bindir}:/bin:/usr/bin:/usr/sbin" HOME="{tmp}" TMPDIR="{tmp}" MEGA2_DEPLOY_LANG="en" MEGA2_DEPLOY_DIR="{deploy_dir}"\n'
                f'{WIZARD_BOOTSTRAP}\n'
                f'TMP_DIR="{tmp}"; TUI_LOG="{tmp}/tui.log"\n'
                f'DEPLOY_DIR="{deploy_dir}"; STATE_DIR="{deploy_dir}"; AUTHORITY_ROOT="{sec_root}"; GATEWAY_DIR="{sec_root}"\n'
                'PROJECT="alpha"; PLATFORM="linux"; MODE="storage"; ACCESS="external"; VOLUME_ACTION="create"\n'
                'dl06_validate_scope_evidence() { echo "UNEXPECTED_DL06" >&2; return 77; }\n'
                'die() { echo "$1" >&2; exit 2; }\n'
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            )
            wiz_proc = subprocess.run(['bash', '-c', wiz_script], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(wiz_proc.returncode, 2)
            self.assertIn('DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED', wiz_proc.stderr)
            self.assertNotIn('UNEXPECTED_DL06', wiz_proc.stderr)
            self.assertEqual((sec_root / 'install.lock').stat().st_mtime_ns, lock_mtime_before)
            self.assertEqual({p.name: p.read_bytes() for p in sec_root.iterdir() if p.is_file()}, before_wiz_files)
            interactive_cli = subprocess.run(
                [
                    str(SCRIPT), '--mode', 'storage-only', '--set', 'deployment.project_name=alpha',
                    '--set', 'database.mode=external',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(interactive_cli.returncode, 2)
            self.assertEqual(json.loads(interactive_cli.stderr)['error']['code'], 'NON_INTERACTIVE_REQUIRED')

    def test_dl27_rotation_gated_on_interrupted_install_and_journals(self):
        # Codex P1-2: rotation/resume must refuse active publication journals and incomplete install state.
        storage_model = {
            'services': {
                'postgres': {'image': 'postgres:18'},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                **upgrade_jobs(),
                'mega2': {'image': 'mega2:1'},
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
        }
        megaui_model = {
            'services': {
                **storage_model['services'],
                'website-db-init': {'command': ['/bin/sh', '-ec', legacy_website_db_init_node_wrapper()]},
                'megaui-collab': {'image': 'collab:1'},
                'megaui-next': {'image': 'megaui:1'},
            },
            'volumes': storage_model['volumes'],
        }
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            psql_log = tmp / 'psql.log'
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            (tmp / 'megaui.json').write_text(json.dumps(megaui_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', log=psql_log)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""\n'
                '  farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            cfg = config()
            sec_args = []
            for key, val in cfg.items():
                short = key.split('database.external_', 1)[1]
                sf = write_secret(tmp / f'{short}.dsn', val)
                sec_args.extend(['--secret-file', f'{key}={sf}'])
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(tmp / 'deploy'),
            }
            sec_root = tmp / 'deploy' / 'secrets' / 'extproj'
            crash_runner = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'orig_atomic = sm.atomic_write\n'
                'target_compose = pathlib.Path(sys.argv[2])\n'
                'def crash_before_compose(path, text):\n'
                '    if pathlib.Path(path) == target_compose:\n'
                '        os._exit(99)\n'
                '    return orig_atomic(path, text)\n'
                'sm.atomic_write = crash_before_compose\n'
                'sm.cli(sys.argv[3:])\n'
            )
            first_args = [
                '--non-interactive', '-p', 'extproj', '--mode', 'storage-only',
                '--set', 'database.mode=external',
                '--set', f'compose.file={tmp / "storage.json"}',
                *sec_args[:4],
            ]
            # Interleaving 1: crash during first install -> rotation refused with zero psql/ALTER calls.
            crashed = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_runner, str(STAGE), str(sec_root / 'deploy-local.compose.yml'), *first_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(crashed.returncode, 99, crashed.stderr)
            psql_log.write_text('', encoding='utf-8')
            regen1 = subprocess.run(
                [sys.executable, '-I', '-B', str(SECRETS_MGR_PY), *first_args, '--regenerate-secrets'],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(regen1.returncode, 2)
            self.assertEqual(json.loads(regen1.stderr)['error']['code'], 'UNMANAGED_VOLUME')
            self.assertEqual(psql_log.read_text(encoding='utf-8'), '')
            self.assertFalse((sec_root / sm.WAL).exists())

            # Complete first install, then crash during megaui upgrade.
            resumed1 = subprocess.run(
                [sys.executable, '-I', '-B', str(SECRETS_MGR_PY), *first_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(resumed1.returncode, 0, resumed1.stderr)
            prior_compose = (sec_root / 'deploy-local.compose.yml').read_text(encoding='utf-8')
            upgrade_args = [
                '--non-interactive', '-p', 'extproj', '--mode', 'megaui',
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=false',
                '--set', f'compose.file={tmp / "megaui.json"}',
                *sec_args,
            ]
            crashed2 = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_runner, str(STAGE), str(sec_root / 'deploy-local.compose.yml'), *upgrade_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(crashed2.returncode, 99, crashed2.stderr)

            # Interleaving 2: rotation during interrupted upgrade refuses BEFORE psql/ALTER and leaves journal intact.
            psql_log.write_text('', encoding='utf-8')
            regen2 = subprocess.run(
                [sys.executable, '-I', '-B', str(SECRETS_MGR_PY), *first_args, '--regenerate-secrets'],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(regen2.returncode, 2)
            self.assertEqual(json.loads(regen2.stderr)['error']['code'], 'UNMANAGED_VOLUME')
            self.assertEqual(psql_log.read_text(encoding='utf-8'), '')
            self.assertIs(sm._read_generation(sec_root)['complete'], False)
            self.assertEqual((sec_root / 'deploy-local.compose.yml').read_text(encoding='utf-8'), prior_compose)
            sm._reconcile_interrupted_publication(sec_root, sec_root / 'deploy-local.compose.yml')
            self.assertIs(sm._read_generation(sec_root)['complete'], True)
            self.assertFalse((sec_root / 'megaui-next.env').exists())

    def test_dl27_public_dry_run_accepts_retained_external_credentials_both_modes(self):
        # Codex P2-1: second preview with --dry-run on installed external project must succeed in both modes.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
            }
            megaui_model = {
                'services': {
                    **storage_model['services'],
                    'website-db-init': {'command': ['/bin/sh', '-ec', legacy_website_db_init_node_wrapper()]},
                    'megaui-collab': {'image': 'collab:1'},
                    'megaui-next': {'image': 'megaui:1'},
                },
                'volumes': storage_model['volumes'],
            }
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            (tmp / 'megaui.json').write_text(json.dumps(megaui_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', fail_engine=tmp / 'fail-engine')
            write_authority_docker_stub(bindir / 'docker')

            cfg = config()
            sec_args = []
            for key, val in cfg.items():
                short = key.split('database.external_', 1)[1]
                sf = write_secret(tmp / f'{short}.dsn', val)
                sec_args.extend(['--secret-file', f'{key}={sf}'])
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin:/usr/sbin',
                'MEGA2_LOCAL_AUTHORITY_DIR': str(tmp / 'local-authority'),
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(tmp / 'deploy'),
            }
            for mode, model_file, mode_secs in (
                ('storage-only', tmp / 'storage.json', sec_args[:4]),
                ('megaui', tmp / 'megaui.json', sec_args),
            ):
                base_cmd = [
                    str(SCRIPT), '--non-interactive',
                    '--set', f'deployment.project_name=dry-{mode}',
                    '--mode', mode,
                    '--set', 'database.mode=external',
                    '--set', 'database.external_prebuilt=false',
                    '--set', f'compose.file={model_file}',
                    *mode_secs,
                ]
                inst = subprocess.run(base_cmd, cwd=str(STAGE), env=env, capture_output=True, text=True, check=False)
                self.assertEqual(inst.returncode, 0, inst.stderr)
                dry = subprocess.run(base_cmd + ['--dry-run'], cwd=str(STAGE), env=env, capture_output=True, text=True, check=False)
                self.assertEqual(dry.returncode, 0, dry.stderr)
                self.assertTrue(json.loads(dry.stdout)['values']['deployment.dry_run'])

    def test_dl27_prebuilt_excludes_website_db_init_exclusive_volume_from_storage_scan(self):
        # Codex P2-2: volume attached only to excluded website-db-init must not trigger UNMANAGED_VOLUME in prebuilt mode.
        ext_vals = dict(config(), **{'deployment.mode': 'megaui', 'database.mode': 'external', 'database.external_prebuilt': True})
        model_init_only = {
            'services': {
                'postgres': {},
                'redis': {},
                'rustfs': {},
                'rustfs-init': {},
                'mega2': {},
                'megaui-next': {},
                'megaui-collab': {},
                'website-db-init': {'volumes': [{'type': 'volume', 'source': 'init-cache', 'target': '/cache'}]},
            },
            'volumes': {'init-cache': {'external': True, 'name': 'init-cache'}},
        }
        with patch.object(sm, 'inspect_volumes', return_value=False):
            self.assertFalse(sm.inspect_model_storage('extproj', model_init_only, ext_vals))

        # Negative case: same external volume attached to mega2 MUST still trigger UNMANAGED_VOLUME.
        model_mega2 = json.loads(json.dumps(model_init_only))
        model_mega2['services']['mega2']['volumes'] = [{'type': 'volume', 'source': 'init-cache', 'target': '/var/lib/mega2'}]
        with patch.object(sm, 'inspect_volumes', return_value=False):
            self.assertTrue(sm.inspect_model_storage('extproj', model_mega2, ext_vals))

    def test_dl27_hyphen_and_dot_role_names_install_rotate_and_resume(self):
        # Codex P2-3: PostgreSQL roles with hyphens or dots must work across install, rotation, and WAL resume.
        for role_name in ('app-prod', 'app.prod'):
            with self.subTest(role_name=role_name), TemporaryDirectory() as temp:
                tmp = Path(temp)
                deploy_dir = tmp / 'deploy'
                root = deploy_dir / 'secrets' / 'alpha'
                vals = dict(config(), **{'deployment.mode': 'storage-only', 'database.external_mega2_url': url(role_name, 'a')})
                env_map = sm.external_env(sm.external_plan(vals, 'storage-only'), {})
                sm.publish(root, env_map)

                biz_file = write_secret(tmp / 'biz.dsn', url(role_name, 'a'))
                admin_file = write_secret(tmp / 'adm.dsn', url('control', 'postgres'))
                state = {'pw': 'p%@$'}

                def fake_psql(command, payload='', env=None):
                    dsn = command[-1]
                    pw = env['PGPASSWORD']
                    sql = payload.strip()
                    if sql.startswith(f'ALTER ROLE "{role_name}" PASSWORD '):
                        pending = json.loads((root / sm.WAL).read_text())['pending_new_secret']
                        state['pw'] = pending
                        raise InterruptedError()
                    if dsn.startswith('postgresql://control@'):
                        if pw != 'p%@$':
                            raise sm.Refusal('AUTH_REJECTED')
                        return 'control\n'
                    if pw != state['pw']:
                        raise sm.Refusal('AUTH_REJECTED')
                    return f'{role_name}\n'

                base_args = [
                    '--non-interactive', '-p', 'alpha', '--mode', 'storage-only',
                    '--deploy-dir', str(deploy_dir),
                    '--secret-file', f'database.external_mega2_url={biz_file}',
                    '--secret-file', f'database.external_admin_url={admin_file}',
                ]
                with patch.object(sm, 'inspect_volumes', return_value=False), \
                        patch.object(sm, 'quiet', side_effect=fake_psql):
                    with self.assertRaises(InterruptedError):
                        sm.cli(base_args + ['--regenerate-secrets'])
                    self.assertTrue((root / sm.WAL).exists())
                    pending = json.loads((root / sm.WAL).read_text())['pending_new_secret']
                    sm.cli(['--non-interactive', '-p', 'alpha', '--mode', 'storage-only', '--deploy-dir', str(deploy_dir)])
                self.assertFalse((root / sm.WAL).exists())
                self.assertIn(pending, (root / 'mega2.env').read_text(encoding='utf-8'))

    def test_dl27_external_compose_uses_explicit_project_and_prebuilt_omits_migrator(self):
        # Claude P2-2: explicit project name catches volume alias collisions even under .dl-stage-* root.
        ext_vals = dict(config(), **{'deployment.mode': 'storage-only', 'database.mode': 'external', 'deployment.project_name': 'myproj'})
        plan = sm.external_plan(ext_vals, 'storage-only')
        env = sm.external_env(plan, {})
        model_alias = {
            'services': {
                'postgres': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
                'redis': {},
                'rustfs': {'volumes': [{'type': 'volume', 'source': 'mega2-rustfs', 'target': '/data'}]},
                'rustfs-init': {},
                'mega2': {},
            },
            'volumes': {
                'mega2-postgres': {},
                'mega2-rustfs': {'name': 'myproj_mega2-postgres'},
            },
        }
        with self.assertRaises(sm.Refusal) as caught:
            sm.render(Path('/tmp/x/.dl-stage-abc123'), model_alias, env, ext_vals)
        self.assertEqual(caught.exception.code, 'AMBIGUOUS_VOLUME_OWNERSHIP')

        # Claude P2-3: external_prebuilt=True omits database.external_migrator_url as well as db_init_admin.
        prebuilt_vals = {
            'deployment.mode': 'megaui',
            'database.mode': 'external',
            'database.external_prebuilt': True,
            'database.external_admin_url': url('control', 'postgres'),
            'database.external_mega2_url': url('app', 'a'),
            'database.external_megaui_url': url('web', 'web'),
        }
        prebuilt_plan = sm.external_plan(prebuilt_vals, 'megaui')
        self.assertTrue(prebuilt_plan['prebuilt'])
        self.assertNotIn('migrator', prebuilt_plan['urls'])
        self.assertNotIn('db_init_admin', prebuilt_plan['urls'])

    def test_dl27_dollar_in_root_path_escaped_for_local_and_external_compose(self):
        # Claude P1-1: literal '$' in root paths stays escaped as '$$' for both local and external Compose.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            local_root = tmp / 'dir$1' / 'secrets' / 'alpha$proj'
            local_root.mkdir(parents=True, mode=0o700)
            local_env = sm.ensure_project_secrets(local_root, mode='storage-only')
            base_model = {
                'services': {
                    'postgres': {},
                    'redis': {},
                    'rustfs': {},
                    'rustfs-init': {},
                    'mega2': {},
                }
            }
            rendered_local = compose_gen.secure_compose(base_model, local_root, local_env)
            sm._verify_compose_env_paths(rendered_local, local_root, set(local_env))
            self.assertEqual(
                rendered_local['services']['mega2']['env_file'][0]['path'],
                str(Path(os.path.abspath(local_root)) / 'mega2.env').replace('$', '$$'),
            )

            ext_vals = dict(config(), **{'deployment.mode': 'storage-only', 'database.mode': 'external'})
            plan = sm.external_plan(ext_vals, 'storage-only')
            ext_env = sm.external_env(plan, {})
            ext_root = tmp / 'ext$dir' / 'secrets' / 'ext$proj'
            ext_root.mkdir(parents=True, mode=0o700)
            rendered_ext = compose_gen.external_compose(base_model, ext_root, plan, ext_env, project='extproj')
            sm._verify_compose_env_paths(rendered_ext, ext_root, set(ext_env))
            self.assertEqual(
                rendered_ext['services']['mega2']['env_file'][0]['path'],
                str(Path(os.path.abspath(ext_root)) / 'mega2.env').replace('$', '$$'),
            )

    def test_dl27_persisted_external_state_supports_regenerate_and_wal_resume_without_admin_url(self):
        # Codex P1-1: persisted deploy-state.json with database.mode=external must not require
        # external_admin_url when resuming WAL or regenerating via business DSN alone.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            deploy_dir = tmp / 'deploy'
            root = deploy_dir / 'secrets' / 'alpha'
            ext_vals = dict(
                config(),
                **{
                    'deployment.mode': 'storage-only',
                    'deployment.project_name': 'alpha',
                    'database.mode': 'external',
                },
            )
            env_map = sm.external_env(sm.external_plan(ext_vals, 'storage-only'), {})
            sm.publish(root, env_map)

            saved_state = options_schema.load_state(
                cli_values={
                    'deployment.platform': 'linux',
                    'deployment.mode': 'storage-only',
                    'deployment.project_name': 'alpha',
                    'deployment.deploy_dir': str(deploy_dir),
                    'database.mode': 'external',
                    'database.external_admin_url': url('control', 'postgres'),
                    'database.external_mega2_url': url('app', 'a'),
                },
                environ={},
            )
            options_schema.save_state(saved_state, deploy_dir / 'deploy-state.json', environ={})

            biz_file = write_secret(tmp / 'biz.dsn', url('app', 'a'))
            state = {'pw': 'p%@$'}

            def fake_psql(command, payload='', env=None):
                pw = env['PGPASSWORD']
                sql = payload.strip()
                if sql.startswith('ALTER ROLE "app" PASSWORD '):
                    pending = json.loads((root / sm.WAL).read_text())['pending_new_secret']
                    state['pw'] = pending
                    raise InterruptedError()
                if pw != state['pw']:
                    raise sm.Refusal('AUTH_REJECTED')
                return 'app\n'

            with patch.dict(os.environ, {'HOME': str(tmp), 'MEGA2_DEPLOY_DIR': str(deploy_dir)}, clear=False), \
                    patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, 'quiet', side_effect=fake_psql):
                # 1. --regenerate-secrets via secrets_mgr.cli without --secret-file database.external_admin_url.
                with self.assertRaises(InterruptedError):
                    sm.cli([
                        '--non-interactive', '-p', 'alpha', '--mode', 'storage-only',
                        '--deploy-dir', str(deploy_dir),
                        '--secret-file', f'database.external_mega2_url={biz_file}',
                        '--regenerate-secrets',
                    ])
                self.assertTrue((root / sm.WAL).exists())
                pending_pw = json.loads((root / sm.WAL).read_text())['pending_new_secret']

                # 2. WAL resume via secrets_mgr.cli without admin URL or --secret-file.
                sm.cli(['--non-interactive', '-p', 'alpha', '--mode', 'storage-only', '--deploy-dir', str(deploy_dir)])
                self.assertFalse((root / sm.WAL).exists())
                self.assertIn(pending_pw, (root / 'mega2.env').read_text(encoding='utf-8'))

                # 3. Also verify top-level app.cli_main accepts --regenerate-secrets over persisted external state without admin URL.
                write_secret(biz_file, f'postgresql://app:{pending_pw}@pg.invalid/a?sslmode=require')
                out, err = io.StringIO(), io.StringIO()
                rc = app.cli_main(
                    [
                        '--non-interactive', '--regenerate-secrets', '--dry-run',
                        '--mode', 'storage-only', '--set', 'deployment.project_name=alpha',
                        '--secret-file', f'database.external_mega2_url={biz_file}',
                    ],
                    environ={'HOME': str(tmp), 'MEGA2_DEPLOY_DIR': str(deploy_dir)},
                    stdout=out,
                    stderr=err,
                )
                self.assertEqual(rc, 0, err.getvalue())

    def test_dl27_large_compose_snapshot_crash_recovery_and_digest_verification(self):
        # Codex P1-2: >1 MiB valid deploy-local.compose.yml (up to 8 MiB) recovers via split snapshot + digest.
        storage_model = {
            'services': {
                'postgres': {'image': 'postgres:18'},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                **upgrade_jobs(),
                'mega2': {'image': 'mega2:1', 'environment': {'PAD': 'x' * (1536 * 1024)}},
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
        }
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            (tmp / 'large.json').write_text(json.dumps(storage_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', fail_engine=tmp / 'fail-engine')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            sec_args = []
            for key in ('database.external_mega2_url', 'database.external_admin_url'):
                sf = write_secret(tmp / f'{key.split(".")[-1]}.dsn', cfg[key])
                sec_args.extend(['--secret-file', f'{key}={sf}'])
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(tmp / 'deploy'),
            }
            install_args = [
                '--non-interactive', '-p', 'extbig', '--mode', 'storage-only',
                '--set', 'database.mode=external',
                '--set', f'compose.file={tmp / "large.json"}',
                *sec_args,
            ]
            first = subprocess.run(
                [sys.executable, '-I', '-B', str(SECRETS_MGR_PY), *install_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            sec_root = tmp / 'deploy' / 'secrets' / 'extbig'
            live_compose = sec_root / 'deploy-local.compose.yml'
            prior_compose = live_compose.read_text(encoding='utf-8')
            self.assertGreater(len(prior_compose.encode('utf-8')), sm.MAX_CREDENTIAL_FILE_BYTES)

            # Simulate crash right before writing new live compose during reinstall.
            crash_runner = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'orig_atomic = sm.atomic_write\n'
                'target_compose = pathlib.Path(sys.argv[2])\n'
                'def crash_before_compose(path, text):\n'
                '    if pathlib.Path(path) == target_compose:\n'
                '        os._exit(99)\n'
                '    return orig_atomic(path, text)\n'
                'sm.atomic_write = crash_before_compose\n'
                'sm.cli(sys.argv[3:])\n'
            )
            crashed = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_runner, str(STAGE), str(live_compose), *install_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(crashed.returncode, 99, crashed.stderr)
            self.assertTrue((sec_root / sm.PUBLISH_TX).exists())
            self.assertTrue((sec_root / sm.PUBLISH_COMPOSE_SNAP).exists())
            self.assertLess((sec_root / sm.PUBLISH_TX).stat().st_size, sm.MAX_CREDENTIAL_FILE_BYTES)

            # Tampered snapshot digest fails closed before recovery overwrite.
            snap_file = sec_root / sm.PUBLISH_COMPOSE_SNAP
            orig_snap = snap_file.read_text(encoding='utf-8')
            sm.atomic_write(snap_file, orig_snap[:-2] + '  ')
            with self.assertRaises(sm.Refusal) as bad_snap:
                sm._reconcile_interrupted_publication(sec_root, live_compose)
            self.assertEqual(bad_snap.exception.code, 'INVALID_PUBLISH_RECORD')
            sm.atomic_write(snap_file, orig_snap)

            resumed = subprocess.run(
                [sys.executable, '-I', '-B', str(SECRETS_MGR_PY), *install_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            self.assertFalse((sec_root / sm.PUBLISH_TX).exists())
            self.assertFalse((sec_root / sm.PUBLISH_COMPOSE_SNAP).exists())
            self.assertEqual(live_compose.read_text(encoding='utf-8'), prior_compose)

    def test_dl27_reinstall_retires_inactive_env_files_and_dry_run_validates_fresh_root_plan(self):
        # Codex P2-1 & P2-2: prebuilt/downgrade reinstall retires inactive envs (restored on crash);
        # fresh-root --dry-run runs external_plan validation before early return.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            megaui_model = {
                'services': {
                    'postgres': {'image': 'postgres:18'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                    'website-db-init': {'command': ['/bin/sh', '-ec', legacy_website_db_init_node_wrapper()]},
                    'megaui-collab': {'image': 'collab:1'},
                    'megaui-next': {'image': 'megaui:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
            }
            (tmp / 'megaui.json').write_text(json.dumps(megaui_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', fail_engine=tmp / 'fail-engine', extra_controls=('engine',))
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            cfg = config()
            sec_files = {}
            for key, val in cfg.items():
                short = key.split('database.external_', 1)[1]
                sec_files[key] = write_secret(tmp / f'{short}.dsn', val)
            all_secs = [arg for k, sf in sec_files.items() for arg in ('--secret-file', f'{k}={sf}')]
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(tmp / 'deploy'),
            }

            # Codex P2-2: fresh root --dry-run must reject mismatched cluster in external_plan.
            bad_views = write_secret(tmp / 'bad-views.dsn', 'postgresql://viewer:pw@other-host.invalid/views?sslmode=require')
            out, err = io.StringIO(), io.StringIO()
            rc_bad = app.cli_main(
                [
                    '--non-interactive', '--dry-run', '--mode', 'storage-only',
                    '--set', 'deployment.project_name=freshbad',
                    '--set', 'database.mode=external',
                    '--secret-file', f'database.external_mega2_url={sec_files["database.external_mega2_url"]}',
                    '--secret-file', f'database.external_admin_url={sec_files["database.external_admin_url"]}',
                    '--secret-file', f'database.external_views_url={bad_views}',
                ],
                environ=env,
                stdout=out,
                stderr=err,
            )
            self.assertEqual(rc_bad, 2)
            self.assertEqual(json.loads(err.getvalue())['error']['code'], 'EXTERNAL_PG_CLUSTER_MISMATCH')

            # Codex P2-1: install megaui prebuilt=false + mega2_migrator -> upgrade to prebuilt=true without mega2_migrator.
            first_args = [
                '-I', '-B', str(SECRETS_MGR_PY),
                '--non-interactive', '-p', 'retireproj', '--mode', 'megaui',
                '--set', 'database.mode=external', '--set', 'database.external_prebuilt=false',
                '--set', f'compose.file={tmp / "megaui.json"}', *all_secs,
            ]
            r1 = subprocess.run([sys.executable, *first_args], cwd=str(STAGE), env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            sec_root = tmp / 'deploy' / 'secrets' / 'retireproj'
            self.assertTrue((sec_root / 'website-db-init.env').exists())
            self.assertTrue((sec_root / 'mega2-migrator.env').exists())
            prior_init = (sec_root / 'website-db-init.env').read_bytes()
            prior_mig = (sec_root / 'mega2-migrator.env').read_bytes()

            prebuilt_secs = [
                arg for k, sf in sec_files.items()
                if k not in ('database.external_db_init_admin_url', 'database.external_migrator_url', 'database.external_mega2_migrator_url')
                for arg in ('--secret-file', f'{k}={sf}')
            ]
            prebuilt_args = [
                '--non-interactive', '-p', 'retireproj', '--mode', 'megaui',
                '--set', 'database.mode=external', '--set', 'database.external_prebuilt=true',
                '--set', f'compose.file={tmp / "megaui.json"}', *prebuilt_secs,
            ]
            write_psql_stub(bindir / 'psql', exclude_engine=True)
            # Rollback restores retired env files on mid-publish crash.
            crash_runner = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'orig_atomic = sm.atomic_write\n'
                'target_compose = pathlib.Path(sys.argv[2])\n'
                'def crash_before_compose(path, text):\n'
                '    if pathlib.Path(path) == target_compose:\n'
                '        os._exit(99)\n'
                '    return orig_atomic(path, text)\n'
                'sm.atomic_write = crash_before_compose\n'
                'sm.cli(sys.argv[3:])\n'
            )
            crashed = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_runner, str(STAGE), str(sec_root / 'deploy-local.compose.yml'), *prebuilt_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(crashed.returncode, 99, crashed.stderr)
            sm._reconcile_interrupted_publication(sec_root, sec_root / 'deploy-local.compose.yml')
            self.assertEqual((sec_root / 'website-db-init.env').read_bytes(), prior_init)
            self.assertEqual((sec_root / 'mega2-migrator.env').read_bytes(), prior_mig)

            r2 = subprocess.run(
                [sys.executable, '-I', '-B', str(SECRETS_MGR_PY), *prebuilt_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertFalse((sec_root / 'website-db-init.env').exists())
            self.assertFalse((sec_root / 'mega2-migrator.env').exists())
            gen_files = sm._read_generation(sec_root)['files']
            self.assertNotIn('website-db-init.env', gen_files)
            self.assertNotIn('mega2-migrator.env', gen_files)

            # Codex R12 P2-2: re-enabling website initialization from valid prebuilt generation succeeds cleanly.
            write_psql_stub(bindir / 'psql', extra_controls=('migrate', 'engine'))
            r3 = subprocess.run([sys.executable, *first_args], cwd=str(STAGE), env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertTrue((sec_root / 'website-db-init.env').is_file())
            self.assertTrue((sec_root / 'mega2-migrator.env').is_file())
            # Still fails closed if any file recorded in the prior generation is missing.
            (sec_root / 'website-db-init.env').unlink()
            write_psql_stub(bindir / 'psql', exclude_engine=True)
            r4 = subprocess.run(prebuilt_secs and [
                sys.executable, '-I', '-B', str(SECRETS_MGR_PY),
                '--non-interactive', '-p', 'retireproj', '--mode', 'megaui',
                '--set', 'database.mode=external', '--set', 'database.external_prebuilt=true',
                '--set', f'compose.file={tmp / "megaui.json"}', *prebuilt_secs,
            ], cwd=str(STAGE), env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r4.returncode, 2)
            self.assertEqual(json.loads(r4.stderr)['error']['code'], 'UNMANAGED_VOLUME')

    def test_dl27_external_install_applies_image_pull_port_bind_overrides_and_refuses_gateway_scope(self):
        # Claude P1-3: non-default image/pull/port/bind overrides are applied cleanly; access.scope=external fails closed.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18', 'ports': [{'target': 5432, 'published': '15433', 'host_ip': '127.0.0.1', 'protocol': 'tcp'}]},
                    'redis': {'image': 'redis:8', 'ports': [{'target': 6379, 'published': '16380', 'host_ip': '127.0.0.1', 'protocol': 'tcp'}]},
                    'rustfs': {'image': 'rustfs:1', 'ports': [{'target': 9000, 'published': '29000', 'host_ip': '127.0.0.1', 'protocol': 'tcp'}]},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1', 'ports': [{'target': 9000, 'published': '9000', 'host_ip': '127.0.0.1', 'protocol': 'tcp'}]},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', fail_engine=tmp / 'fail-engine')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            rustfs_bind = tmp / 'binds' / 'rustfs'
            rustfs_bind.mkdir(parents=True, mode=0o700)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }

            # 1. Unsupported access.scope=external gateway override refuses fail-closed before mutations.
            out_gw, err_gw = io.StringIO(), io.StringIO()
            rc_gw = app.cli_main(
                [
                    '--non-interactive', '--mode', 'storage-only',
                    '--set', 'deployment.project_name=ovrproj',
                    '--set', 'database.mode=external',
                    '--set', 'access.scope=external',
                    '--set', 'access.domain=mega.example.test',
                    '--set', f'compose.file={tmp / "storage.json"}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ],
                environ=env,
                stdout=out_gw,
                stderr=err_gw,
            )
            self.assertEqual(rc_gw, 2)
            self.assertEqual(json.loads(err_gw.getvalue())['error']['code'], 'UNSUPPORTED_EXTERNAL_OVERRIDE')

            # 2. Image, pull_policy, port, and bind overrides apply cleanly to the rendered external Compose.
            out_ok, err_ok = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                rc_ok = app.cli_main(
                    [
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=ovrproj',
                        '--set', 'deployment.platform=macos',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "storage.json"}',
                        '--set', 'images.mega2=custom.registry.example/mega2:v9',
                        '--set', 'images.pull_policy=missing',
                        '--set', 'ports.mega2_http=19000',
                        '--set', f'paths.rustfs_dir={rustfs_bind}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ],
                    environ=env,
                    stdout=out_ok,
                    stderr=err_ok,
                )
            self.assertEqual(rc_ok, 0, err_ok.getvalue())
            rendered = json.loads((deploy_dir / 'secrets' / 'ovrproj' / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
            mega2_svc = rendered['services']['mega2']
            self.assertEqual(mega2_svc['image'], 'custom.registry.example/mega2:v9')
            self.assertEqual(mega2_svc['pull_policy'], 'missing')
            self.assertIn('19000', json.dumps(mega2_svc['ports']))
            self.assertEqual(rendered['services']['rustfs']['volumes'][0]['source'], str(rustfs_bind.absolute()))

            # 3. Linux host-network port override updates healthcheck.test (never emits literal healthcheck_test).
            linux_storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24', 'ports': ['127.0.0.1:15433:5432']},
                    'redis': {'image': 'redis:8', 'ports': ['127.0.0.1:16380:6379']},
                    'rustfs': {'image': 'rustfs:1', 'ports': ['127.0.0.1:29000:9000']},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'network_mode': 'host',
                        'command': ['service', 'http', '--host', '0.0.0.0', '--port', '9000'],
                        'healthcheck': {
                            'test': ['CMD', 'curl', '-fsS', 'http://127.0.0.1:9000/api/v1/status'],
                            'interval': '10s',
                        },
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            (tmp / 'linux-storage.json').write_text(json.dumps(linux_storage_model), encoding='utf-8')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then\n'
                '      if grep -q "healthcheck_test" "$farg"; then echo "invalid healthcheck_test" >&2; exit 1; fi\n'
                '      exit 0\n'
                '    fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            out_lx, err_lx = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                rc_lx = app.cli_main(
                    [
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=lxproj',
                        '--set', 'deployment.platform=linux',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "linux-storage.json"}',
                        '--set', 'ports.mega2_http=19000',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ],
                    environ=env,
                    stdout=out_lx,
                    stderr=err_lx,
                )
            self.assertEqual(rc_lx, 0, err_lx.getvalue())
            lx_rendered = json.loads((deploy_dir / 'secrets' / 'lxproj' / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
            lx_mega2 = lx_rendered['services']['mega2']
            self.assertNotIn('healthcheck_test', lx_mega2)
            self.assertIn('http://127.0.0.1:19000/api/v1/status', lx_mega2['healthcheck']['test'])
            self.assertEqual(lx_mega2['healthcheck']['interval'], '10s')

    def test_dl27_bounded_per_file_rollback_journal_large_envs_crash_recovery(self):
        # Codex P1-2: aggregate >1 MiB env snapshots use bounded per-file .install-publish.snaps/ and recover cleanly.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', fail_engine=tmp / 'fail-engine')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            deploy_dir = tmp / 'deploy'
            root = deploy_dir / 'secrets' / 'bigproj'
            root.mkdir(parents=True, mode=0o700)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }
            out_init, err_init = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                rc_init = app.cli_main(
                    [
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=bigproj',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "storage.json"}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ],
                    environ=env,
                    stdout=out_init,
                    stderr=err_init,
                )
            self.assertEqual(rc_init, 0, err_init.getvalue())
            # Add two ~700 KiB env files (>1.4 MiB aggregate > 1 MiB limit) and pre-existing compose marker.
            big1 = 'EXTRA_ONE=' + ('A' * 700000) + '\n'
            big2 = 'EXTRA_TWO=' + ('B' * 700000) + '\n'
            sm.atomic_write(root / 'extra1.env', big1)
            sm.atomic_write(root / 'extra2.env', big2)
            live_compose = root / 'deploy-local.compose.yml'
            sm.atomic_write(live_compose, json.dumps({'services': {'mega2': {'image': 'prior:1'}}}) + '\n')
            # Simulate a hard kill (os._exit) right after PUBLISH_TX + .install-publish.snaps/ are written.
            child = (
                'import json, os, sys\n'
                'from pathlib import Path\n'
                'from unittest.mock import patch\n'
                'sys.path.insert(0, sys.argv[1])\n'
                'from deploy_local.py import config_loader, secrets_mgr as sm\n'
                'live_compose = Path(sys.argv[2])\n'
                'st = config_loader.load_state(environ=os.environ, cli_ops=json.loads(sys.argv[3]))\n'
                'real_atomic_write = sm.atomic_write\n'
                'def crash_at_compose(path, text):\n'
                '    if Path(path) == live_compose:\n'
                '        os._exit(9)\n'
                '    return real_atomic_write(path, text)\n'
                'with patch.object(sm, "atomic_write", side_effect=crash_at_compose):\n'
                '    sm.install_external_from_state(st)\n'
            )
            cli_ops_json = json.dumps([
                ['cli_flag', ['deployment.non_interactive', True]],
                ['cli_flag', ['deployment.mode', 'storage-only']],
                ['set', 'deployment.project_name=bigproj'],
                ['set', 'database.mode=external'],
                ['set', f'compose.file={tmp / "storage.json"}'],
                ['secret-file', f'database.external_mega2_url={app_f}'],
                ['secret-file', f'database.external_admin_url={adm_f}'],
            ])
            proc = subprocess.run(
                [sys.executable, '-I', '-B', '-c', child, str(STAGE / 'scripts'), str(live_compose), cli_ops_json],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 9, proc.stderr)

            # Re-install/recovery must reconcile bounded journal (>1 MiB aggregate) and clean .install-publish.snaps.
            pub_tx = root / sm.PUBLISH_TX
            snap_dir = root / sm.PUBLISH_SNAP_DIR
            self.assertTrue(pub_tx.is_file())
            self.assertLess(pub_tx.stat().st_size, sm.MAX_CREDENTIAL_FILE_BYTES)
            self.assertTrue(snap_dir.is_dir())
            sm._reconcile_interrupted_publication(root, live_compose)
            self.assertFalse(pub_tx.exists())
            self.assertFalse(snap_dir.exists())
            self.assertEqual((root / 'extra1.env').read_text(encoding='utf-8'), big1)
            self.assertEqual((root / 'extra2.env').read_text(encoding='utf-8'), big2)
            self.assertEqual(json.loads(live_compose.read_text(encoding='utf-8'))['services']['mega2']['image'], 'prior:1')

    def test_dl27_active_mega2_migrator_service_requires_external_migrator_url(self):
        # Codex P2-1: active mega2-migrator in Compose model requires database.external_mega2_migrator_url.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            migrator_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                    'mega2-migrator': {'image': 'mega2-migrator:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            (tmp / 'migrator.json').write_text(json.dumps(migrator_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', fail_engine=tmp / 'fail-engine')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            mig_f = write_secret(tmp / 'mig.dsn', cfg['database.external_mega2_migrator_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }
            out_fail, err_fail = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                rc_fail = app.cli_main(
                    [
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=migproj',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "migrator.json"}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ],
                    environ=env,
                    stdout=out_fail,
                    stderr=err_fail,
                )
            self.assertEqual(rc_fail, 2)
            self.assertEqual(json.loads(err_fail.getvalue())['error']['code'], 'EXTERNAL_PG_MISSING_MEGA2_MIGRATOR_URL')

            # Codex R12 P2-1: active mega2-migrator with failing credentials must refuse BEFORE publication/up.
            (tmp / 'fail-engine').write_text('1', encoding='utf-8')
            write_psql_stub(bindir / 'psql', fail_engine=tmp / 'fail-engine', extra_controls=('engine',))
            out_bad_mig, err_bad_mig = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                rc_bad_mig = app.cli_main(
                    [
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=migproj',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "migrator.json"}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                        '--secret-file', f'database.external_mega2_migrator_url={mig_f}',
                    ],
                    environ=env,
                    stdout=out_bad_mig,
                    stderr=err_bad_mig,
                )
            self.assertEqual(rc_bad_mig, 2)
            self.assertEqual(json.loads(err_bad_mig.getvalue())['error']['code'], 'PROBE_FAILED')
            self.assertFalse((deploy_dir / 'secrets' / 'migproj' / 'mega2-migrator.env').exists())
            (tmp / 'fail-engine').unlink()

            out_ok, err_ok = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                rc_ok = app.cli_main(
                    [
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=migproj',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "migrator.json"}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                        '--secret-file', f'database.external_mega2_migrator_url={mig_f}',
                    ],
                    environ=env,
                    stdout=out_ok,
                    stderr=err_ok,
                )
            self.assertEqual(rc_ok, 0, err_ok.getvalue())
            self.assertTrue((deploy_dir / 'secrets' / 'migproj' / 'mega2-migrator.env').is_file())

    def test_dl27_public_print_config_validates_external_plan_and_saved_state_wizard_refusal(self):
        # Codex P2-2 + Claude P2-1: app.py --print-config runs external_plan; STATE_DIR deploy-state.json blocks wizard.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            cfg = config()
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }
            out_pc, err_pc = io.StringIO(), io.StringIO()
            rc_pc = app.cli_main(
                [
                    '--non-interactive', '--mode', 'storage-only',
                    '--set', 'deployment.project_name=pcproj',
                    '--set', 'database.mode=external',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--print-config',
                ],
                environ=env,
                stdout=out_pc,
                stderr=err_pc,
            )
            self.assertEqual((rc_pc, out_pc.getvalue()), (2, ''))
            self.assertEqual(json.loads(err_pc.getvalue())['error']['code'], 'EXTERNAL_PG_MISSING_MEGA2_URL')
            self.assertFalse((deploy_dir / 'secrets' / 'pcproj').exists())

            # Saved deploy-state.json with database.mode=external also refuses interactive apply_stack cleanly.
            state_dir = tmp / 'wiz-state'
            state_dir.mkdir(mode=0o700)
            (state_dir / 'deploy-state.json').write_text(
                json.dumps({'schema_version': 1, 'values': {'database.mode': 'external'}}),
                encoding='utf-8',
            )
            gw_dir = state_dir / 'secrets' / 'alpha'
            gw_dir.mkdir(parents=True, mode=0o700)
            wiz_script = (
                'set -euo pipefail\n'
                f'export HOME="{tmp}" TMPDIR="{tmp}" MEGA2_DEPLOY_LANG="en" MEGA2_DEPLOY_DIR="{state_dir}"\n'
                f'{WIZARD_BOOTSTRAP}\n'
                f'TMP_DIR="{tmp}"; TUI_LOG="{tmp}/tui.log"\n'
                f'STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"\n'
                f'GATEWAY_DIR="{gw_dir}"; AUTHORITY_ROOT="{gw_dir}"\n'
                'PROJECT="alpha"; PLATFORM="linux"; MODE="storage"; ACCESS="external"; VOLUME_ACTION="create"\n'
                'dl06_validate_scope_evidence() { :; }\n'
                'die() { echo "$1" >&2; exit 2; }\n'
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            )
            wiz_proc = subprocess.run(['bash', '-c', wiz_script], capture_output=True, text=True, check=False)
            self.assertEqual(wiz_proc.returncode, 2)
            self.assertIn('DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED', wiz_proc.stderr)
            self.assertFalse((gw_dir / 'install.lock').exists())

            # Codex R18 P2-2: truncated deploy-state.json AND failing run_python_code (rc 1) refuse fail-closed
            # BEFORE dl06_validate_scope_evidence (sentinel exit 77) or install.lock creation.
            trunc_dir = tmp / 'wiz-trunc'
            trunc_dir.mkdir(mode=0o700)
            (trunc_dir / 'deploy-state.json').write_text('{"values": {"database.mode":', encoding='utf-8')
            trunc_gw = trunc_dir / 'secrets' / 'alpha'
            trunc_gw.mkdir(parents=True, mode=0o700)
            for label, mode_src, hook_py in (
                ('truncated', '{"values": {"database.mode":', ''),
                ('dangling', None, ''),
                ('list_json', '["external"]', ''),
                ('values_list', json.dumps({'version': 1, 'values': ['external']}), ''),
                (
                    'py_fail',
                    json.dumps({'schema_version': 1, 'values': {'database.mode': 'external'}}),
                    'orig_rpc() { run_python_code "$@"; }\n'
                    'seen_rpc=0\n'
                    'run_python_code() { seen_rpc=$((seen_rpc + 1)); if [ "$seen_rpc" -eq 1 ]; then return 1; fi; orig_rpc "$@"; }\n',
                ),
            ):
                with self.subTest(wizard_fail_closed=label):
                    ds_path = trunc_dir / 'deploy-state.json'
                    if os.path.lexists(ds_path):
                        ds_path.unlink()
                    if mode_src is None:
                        os.symlink(str(trunc_dir / 'missing-target.json'), ds_path)
                    else:
                        ds_path.write_text(mode_src, encoding='utf-8')
                    fail_script = (
                        'set -euo pipefail\n'
                        f'export HOME="{tmp}" TMPDIR="{tmp}" MEGA2_DEPLOY_LANG="en" MEGA2_DEPLOY_DIR="{trunc_dir}"\n'
                        f'{WIZARD_BOOTSTRAP}\n'
                        f'TMP_DIR="{tmp}"; TUI_LOG="{tmp}/tui.log"\n'
                        f'STATE_DIR="{trunc_dir}"; DEPLOY_DIR="{trunc_dir}"\n'
                        f'GATEWAY_DIR="{trunc_gw}"; AUTHORITY_ROOT="{trunc_gw}"\n'
                        'PROJECT="alpha"; PLATFORM="linux"; MODE="storage"; ACCESS="external"; VOLUME_ACTION="create"\n'
                        f'{hook_py}'
                        'dl06_validate_scope_evidence() { echo "REACHED_SCOPE" >&2; exit 77; }\n'
                        'die() { echo "$1" >&2; exit 2; }\n'
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                    )
                    f_proc = subprocess.run(['bash', '-c', fail_script], capture_output=True, text=True, check=False)
                    self.assertEqual(f_proc.returncode, 2, f_proc.stderr)
                    self.assertNotIn('REACHED_SCOPE', f_proc.stderr)
                    self.assertFalse((trunc_gw / 'install.lock').exists())

    def test_dl27_incomplete_reinstall_manifest_and_post_commit_cleanup_resume(self):
        # Codex R12 P1-1 & P1-2: empty/incomplete reinstall manifests refuse INVALID_PUBLISH_RECORD preserving live files,
        # and OSError/interruption at post-commit cleanup steps never rolls back committed files and resumes idempotently.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }
            args_storage = [
                '--non-interactive', '--mode', 'storage-only',
                '--set', 'deployment.project_name=recproj',
                '--set', 'database.mode=external',
                '--set', f'compose.file={tmp / "storage.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            out0, err0 = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                self.assertEqual(app.cli_main(args_storage, environ=env, stdout=out0, stderr=err0), 0, err0.getvalue())
            sec_root = deploy_dir / 'secrets' / 'recproj'
            live_compose = sec_root / 'deploy-local.compose.yml'
            unrelated = sec_root / 'custom-keep.env'
            sm.atomic_write(unrelated, 'KEEP=1\n')
            prior_mega2 = (sec_root / 'mega2.env').read_bytes()
            prior_compose = live_compose.read_bytes()

            # P1-1 + Claude P2-1: real-snapshot incomplete reinstall manifest (missing one prior file) AND empty manifest
            # refuse INVALID_PUBLISH_RECORD at _reconcile_interrupted_publication without deleting live files.
            gen_snapshot_text = (sec_root / sm.GENERATION_FILE).read_text(encoding='utf-8')
            gen_snapshot_raw = gen_snapshot_text.encode('utf-8')
            snap_dir_p2 = sec_root / sm.PUBLISH_SNAP_DIR
            sm.private_root(snap_dir_p2, create=True)
            sm._write_atomic_raw(snap_dir_p2 / sm.GENERATION_FILE, gen_snapshot_text)
            sm._write_atomic_raw(sec_root / sm.PUBLISH_COMPOSE_SNAP, prior_compose.decode('utf-8'))
            # Mark live generation incomplete mid-publish as crash recovery would encounter.
            sm.atomic_write(sec_root / sm.GENERATION_FILE, json.dumps({'version': 1, 'complete': False, 'files': []}))
            for enc_name, bad_manifest in (
                (
                    'file_digests_missing',
                    {
                        'version': 1,
                        'kind': 'reinstall',
                        'compose_path': str(live_compose),
                        'compose_present': True,
                        'compose_sha256': hashlib.sha256(prior_compose).hexdigest(),
                        'compose_bytes': len(prior_compose),
                        'owned_envs': ['mega2.env', 'rustfs.env', 'rustfs-init.env'],
                        'file_digests': {
                            sm.GENERATION_FILE: {
                                'sha256': hashlib.sha256(gen_snapshot_raw).hexdigest(),
                                'bytes': len(gen_snapshot_raw),
                            },
                        },
                    },
                ),
                (
                    'inline_files_missing',
                    {
                        'version': 1,
                        'kind': 'reinstall',
                        'compose_path': str(live_compose),
                        'compose_present': True,
                        'compose_sha256': hashlib.sha256(prior_compose).hexdigest(),
                        'compose_bytes': len(prior_compose),
                        'owned_envs': ['mega2.env', 'rustfs.env', 'rustfs-init.env'],
                        'files': {
                            sm.GENERATION_FILE: gen_snapshot_text,
                        },
                    },
                ),
            ):
                with self.subTest(incomplete_manifest=enc_name):
                    sm.atomic_write(sec_root / sm.PUBLISH_TX, json.dumps(bad_manifest))
                    with self.assertRaisesRegex(sm.Refusal, '^INVALID_PUBLISH_RECORD$'):
                        sm._reconcile_interrupted_publication(sec_root, live_compose)
                    self.assertEqual((sec_root / 'mega2.env').read_bytes(), prior_mega2)
                    self.assertEqual(live_compose.read_bytes(), prior_compose)
                    self.assertEqual(unrelated.read_text(encoding='utf-8'), 'KEEP=1\n')
            sm._cleanup_committed_publication(sec_root)
            sm.atomic_write(sec_root / sm.GENERATION_FILE, gen_snapshot_text)

            sm.atomic_write(sec_root / sm.PUBLISH_TX, json.dumps({'version': 1, 'kind': 'reinstall', 'file_digests': {}}))
            with self.assertRaisesRegex(sm.Refusal, '^INVALID_PUBLISH_RECORD$'):
                sm._reconcile_interrupted_publication(sec_root, live_compose)
            self.assertEqual((sec_root / 'mega2.env').read_bytes(), prior_mega2)
            self.assertEqual(live_compose.read_bytes(), prior_compose)
            self.assertEqual(unrelated.read_text(encoding='utf-8'), 'KEEP=1\n')
            (sec_root / sm.PUBLISH_TX).unlink()

            # P1-2: inject OSError at each unlink / sync_dir step during post-commit cleanup; committed files stay intact & resume cleans up.
            real_unlink = Path.unlink
            real_sync = sm.sync_dir
            for fail_step in ('snap_unlink', 'dir_sync_1', 'tx_unlink', 'dir_sync_2'):
                with self.subTest(post_commit_fail=fail_step):
                    st_fail = {'hit': False, 'syncs': 0, 'unlinks': 0}

                    def step_unlink(self_path, missing_ok=False):
                        if Path(self_path) == sec_root / sm.PUBLISH_COMPOSE_SNAP:
                            st_fail['unlinks'] += 1
                            if fail_step == 'snap_unlink' and not st_fail['hit']:
                                st_fail['hit'] = True
                                raise OSError('snap unlink failed')
                        if Path(self_path) == sec_root / sm.PUBLISH_TX and fail_step == 'tx_unlink' and not st_fail['hit']:
                            st_fail['hit'] = True
                            raise OSError('tx unlink failed')
                        return real_unlink(self_path, missing_ok=missing_ok)

                    def step_sync(root_arg):
                        real_sync(root_arg)
                        if Path(root_arg) == sec_root and os.path.lexists(sec_root / sm.PUBLISH_TX):
                            if sm._read_generation(sec_root).get('complete') is True:
                                st_fail['syncs'] += 1
                                if fail_step == 'dir_sync_1' and st_fail['syncs'] == 1 and not st_fail['hit']:
                                    st_fail['hit'] = True
                                    raise OSError('sync 1 failed')
                                if fail_step == 'dir_sync_2' and st_fail['syncs'] == 2 and not st_fail['hit']:
                                    st_fail['hit'] = True
                                    raise OSError('sync 2 failed')

                    st_obj = config_loader.load_state(environ=env, cli_ops=[
                        ('cli_flag', ('deployment.non_interactive', True)),
                        ('cli_flag', ('deployment.mode', 'storage-only')),
                        ('set', 'deployment.project_name=recproj'),
                        ('set', 'database.mode=external'),
                        ('set', f'compose.file={tmp / "storage.json"}'),
                        ('secret-file', f'database.external_mega2_url={app_f}'),
                        ('secret-file', f'database.external_admin_url={adm_f}'),
                    ])
                    with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False), \
                            patch.object(Path, 'unlink', step_unlink), \
                            patch.object(sm, 'sync_dir', side_effect=step_sync):
                        with self.assertRaises(OSError):
                            sm.install_external_from_state(st_obj)
                    self.assertTrue(sm._read_generation(sec_root).get('complete'))
                    self.assertTrue(live_compose.exists())
                    self.assertEqual(unrelated.read_text(encoding='utf-8'), 'KEEP=1\n')
                    # Recovery retry succeeds cleanly & leaves no journal or snapshots.
                    out_r, err_r = io.StringIO(), io.StringIO()
                    with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                        self.assertEqual(app.cli_main(args_storage, environ=env, stdout=out_r, stderr=err_r), 0, err_r.getvalue())
                    self.assertFalse((sec_root / sm.PUBLISH_TX).exists())
                    self.assertFalse((sec_root / sm.PUBLISH_COMPOSE_SNAP).exists())
                    self.assertFalse((sec_root / sm.PUBLISH_SNAP_DIR).exists())

    def test_dl27_external_dry_run_retained_rustfs_and_inprocess_enospc_rollback(self):
        # Claude R12 P2-1 & P2-2: external --dry-run with retained paths.rustfs_dir refuses UNMANAGED_VOLUME;
        # in-process ENOSPC on atomic_write(deploy-local.compose.yml) during megaui upgrade restores cleanly and retries.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            megaui_model = {
                'services': {
                    **storage_model['services'],
                    'megaui-next': {'image': 'web:1'},
                    'megaui-collab': {'image': 'collab:1'},
                },
                'volumes': dict(storage_model['volumes']),
            }
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            (tmp / 'megaui.json').write_text(json.dumps(megaui_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            web_f = write_secret(tmp / 'web.dsn', cfg['database.external_megaui_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }

            # Claude P2-1: populated paths.rustfs_dir in external --dry-run refuses UNMANAGED_VOLUME.
            rustfs_pop = tmp / 'rustfs-populated'
            (rustfs_pop / 'mega2').mkdir(parents=True)
            (rustfs_pop / 'mega2' / 'obj').write_text('data', encoding='utf-8')
            out_dry, err_dry = io.StringIO(), io.StringIO()
            prev_dry_cwd = os.getcwd()
            os.chdir(_storage_cwd(tmp))
            try:
                with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                    rc_dry = app.cli_main(
                        [
                            '--non-interactive', '--mode', 'storage-only',
                            '--set', 'deployment.project_name=dryrfs',
                            '--set', 'database.mode=external',
                            '--set', f'paths.rustfs_dir={rustfs_pop}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                            '--dry-run',
                        ],
                        environ=env,
                        stdout=out_dry,
                        stderr=err_dry,
                    )
            finally:
                os.chdir(prev_dry_cwd)
            self.assertEqual((rc_dry, out_dry.getvalue()), (2, ''))
            self.assertEqual(json.loads(err_dry.getvalue())['error']['code'], 'UNMANAGED_VOLUME')

            # Claude P2-2: in-process ENOSPC on deploy-local.compose.yml during megaui upgrade restores cleanly and retries.
            out_s, err_s = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                self.assertEqual(app.cli_main([
                    '--non-interactive', '--mode', 'storage-only',
                    '--set', 'deployment.project_name=enospcproj',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={tmp / "storage.json"}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], environ=env, stdout=out_s, stderr=err_s), 0, err_s.getvalue())
            sec_root = deploy_dir / 'secrets' / 'enospcproj'
            before_bytes = _credential_snapshot(sec_root)

            real_atomic_write = sm.atomic_write
            hit_enospc = {'done': False}

            def fail_once_compose(path, text):
                if Path(path) == sec_root / 'deploy-local.compose.yml' and not hit_enospc['done']:
                    hit_enospc['done'] = True
                    raise OSError(28, 'No space left on device')
                return real_atomic_write(path, text)

            upgrade_args = [
                '--non-interactive', '--mode', 'megaui',
                '--set', 'deployment.project_name=enospcproj',
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=true',
                '--set', f'compose.file={tmp / "megaui.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
                '--secret-file', f'database.external_megaui_url={web_f}',
            ]
            out_fail, err_fail = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False), \
                    patch.object(sm, 'atomic_write', side_effect=fail_once_compose):
                rc_fail = app.cli_main(upgrade_args, environ=env, stdout=out_fail, stderr=err_fail)
            self.assertEqual(rc_fail, 2)
            self.assertTrue(hit_enospc['done'])
            self.assertEqual(json.loads(err_fail.getvalue())['error']['code'], 'OPERATION_FAILED')
            self.assertEqual(_credential_snapshot(sec_root), before_bytes)
            self.assertTrue(sm._read_generation(sec_root).get('complete'))

            out_u, err_u = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                self.assertEqual(app.cli_main(upgrade_args, environ=env, stdout=out_u, stderr=err_u), 0, err_u.getvalue())
            self.assertTrue((sec_root / 'megaui-next.env').is_file())
            self.assertTrue((sec_root / 'megaui-collab.env').is_file())

    def test_dl27_two_crash_first_install_unmanaged_env_preservation_print_dry_run_and_state_conflict(self):
        storage_model = {
            'services': {
                'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                'rustfs-init': {'image': 'rustfs:1'},
                **upgrade_jobs(),
                'mega2': {'image': 'mega2:1', 'depends_on': {'postgres': {}, 'redis': {}},
                          'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2'}},
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
        }
        megaui_model = {
            'services': {
                **storage_model['services'],
                'website-db-init': {'command': ['/bin/sh', '-ec', legacy_website_db_init_node_wrapper()]},
                'megaui-collab': {'image': 'collab:1'},
                'megaui-next': {'image': 'megaui:1', 'depends_on': ['website-db-init', 'mega2']},
            },
            'volumes': storage_model['volumes'],
        }
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            (tmp / 'megaui.json').write_text(json.dumps(megaui_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            web_f = write_secret(tmp / 'web.dsn', cfg['database.external_megaui_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }

            # Codex P1-1: 2-interruption first-install (crash after FIRST_PUBLISH_TX, then crash after PUBLISH_TX);
            # 3rd attempt recovers cleanly as first-install with zero leftover journals.
            p11_args = [
                '--non-interactive', '-p', 'p11proj', '--mode', 'storage-only',
                '--deploy-dir', str(deploy_dir),
                '--set', 'database.mode=external',
                '--set', f'compose.file={tmp / "storage.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            sec_p11 = deploy_dir / 'secrets' / 'p11proj'
            crash_raw_runner = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'orig_raw = sm._write_atomic_raw\n'
                'target_tx = pathlib.Path(sys.argv[2])\n'
                'def crash_after(path, text):\n'
                '    orig_raw(path, text)\n'
                '    if pathlib.Path(path) == target_tx:\n'
                '        os._exit(99)\n'
                'sm._write_atomic_raw = crash_after\n'
                'sm.cli(sys.argv[3:])\n'
            )
            crash_compose_runner = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'orig_atomic = sm.atomic_write\n'
                'target_compose = pathlib.Path(sys.argv[2])\n'
                'def crash_before(path, text):\n'
                '    if pathlib.Path(path) == target_compose:\n'
                '        os._exit(99)\n'
                '    return orig_atomic(path, text)\n'
                'sm.atomic_write = crash_before\n'
                'sm.cli(sys.argv[3:])\n'
            )

            c1 = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_raw_runner, str(STAGE), str(sec_p11 / sm.FIRST_PUBLISH_TX), *p11_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(c1.returncode, 99, c1.stderr)
            self.assertTrue((sec_p11 / sm.FIRST_PUBLISH_TX).exists())
            self.assertFalse((sec_p11 / sm.PUBLISH_TX).exists())

            c2 = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_compose_runner, str(STAGE), str(sec_p11 / 'deploy-local.compose.yml'), *p11_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(c2.returncode, 99, c2.stderr)
            self.assertTrue((sec_p11 / sm.FIRST_PUBLISH_TX).exists())
            self.assertEqual(json.loads((sec_p11 / sm.PUBLISH_TX).read_text())['kind'], 'first-install')

            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                sm.cli(p11_args)
            gen11 = sm._read_generation(sec_p11)
            self.assertTrue(gen11 and gen11.get('complete'))
            for jname in (sm.FIRST_PUBLISH_TX, sm.PUBLISH_TX, sm.PUBLISH_COMPOSE_SNAP, sm.PUBLISH_SNAP_DIR):
                self.assertFalse((sec_p11 / jname).exists(), jname)

            # Codex P1-2: non-managed custom-keep.env (both pre-existing & modified/created mid-crash) is never
            # included in .generation.json, deleted on rollback, or overwritten by crash recovery.
            custom_pre = sec_p11 / 'custom-keep.env'
            sm.atomic_write(custom_pre, 'PRE=1\n')
            upgrade_p11 = [
                '--non-interactive', '-p', 'p11proj', '--mode', 'megaui',
                '--deploy-dir', str(deploy_dir),
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=true',
                '--set', f'compose.file={tmp / "megaui.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
                '--secret-file', f'database.external_megaui_url={web_f}',
            ]
            custom_post = sec_p11 / 'custom-late.env'
            c3 = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_compose_runner, str(STAGE), str(sec_p11 / 'deploy-local.compose.yml'), *upgrade_p11],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(c3.returncode, 99, c3.stderr)
            self.assertTrue((sec_p11 / sm.PUBLISH_TX).exists())
            sm.atomic_write(custom_pre, 'PRE=mutated\n')
            sm.atomic_write(custom_post, 'LATE=1\n')

            # Recovery reconcile must preserve both PRE=mutated and custom-late.env without putting them in generation.
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                sm.cli(upgrade_p11)
            self.assertEqual(custom_pre.read_text(encoding='utf-8'), 'PRE=mutated\n')
            self.assertEqual(custom_post.read_text(encoding='utf-8'), 'LATE=1\n')
            self.assertNotIn('custom-keep.env', sm._read_generation(sec_p11).get('files', []))
            self.assertNotIn('custom-late.env', sm._read_generation(sec_p11).get('files', []))

            # Codex P2-1: --dry-run combined with --print-config on external mode refuses UNMANAGED_VOLUME on retained RustFS.
            write_psql_stub(bindir / 'psql')
            rustfs_pop = tmp / 'rustfs-print-pop'
            (rustfs_pop / 'mega2').mkdir(parents=True)
            (rustfs_pop / 'mega2' / 'blob').write_text('x', encoding='utf-8')
            out_pc, err_pc = io.StringIO(), io.StringIO()
            prev_pc_cwd = os.getcwd()
            os.chdir(_storage_cwd(tmp))
            try:
                with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                    rc_pc = app.cli_main(
                        [
                            '--print-config', '--dry-run', '--mode', 'storage-only',
                            '--set', 'deployment.project_name=pcdry',
                            '--set', 'database.mode=external',
                            '--set', f'paths.rustfs_dir={rustfs_pop}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ],
                        environ=env,
                        stdout=out_pc,
                        stderr=err_pc,
                    )
            finally:
                os.chdir(prev_pc_cwd)
            self.assertEqual((rc_pc, out_pc.getvalue()), (2, ''))
            self.assertEqual(json.loads(err_pc.getvalue())['error']['code'], 'UNMANAGED_VOLUME')

            # Claude P2-2 + Codex R19 P2-2: EXTERNAL_PG_STATE_CONFLICT when local postgres.env exists on --dry-run,
            # --print-config --dry-run, and live rerun across app.cli_main and standalone sm.cli; plain --print-config
            # returns redacted config rc 0 without reading retained secrets/ state.
            sm.atomic_write(sec_p11 / 'postgres.env', 'POSTGRES_PASSWORD=localpw\n')
            for conflict_extra in (['--dry-run'], ['--print-config', '--dry-run'], []):
                out_cf, err_cf = io.StringIO(), io.StringIO()
                with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                    rc_cf = app.cli_main(
                        [
                            '--non-interactive', '--mode', 'storage-only',
                            '--set', 'deployment.project_name=p11proj',
                            '--set', 'database.mode=external',
                            '--set', f'compose.file={tmp / "storage.json"}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                            *conflict_extra,
                        ],
                        environ=env,
                        stdout=out_cf,
                        stderr=err_cf,
                    )
                self.assertEqual(rc_cf, 2, conflict_extra)
                self.assertEqual(json.loads(err_cf.getvalue())['error']['code'], 'EXTERNAL_PG_STATE_CONFLICT')
                self.assertEqual((sec_p11 / 'postgres.env').read_text(encoding='utf-8'), 'POSTGRES_PASSWORD=localpw\n')
                if conflict_extra:
                    with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_STATE_CONFLICT$'):
                        with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                            sm.cli([
                                '--non-interactive', '-p', 'p11proj', '--deploy-dir', str(deploy_dir),
                                '--mode', 'storage-only', '--set', 'database.mode=external',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                                *conflict_extra,
                            ])
            out_plain, err_plain = io.StringIO(), io.StringIO()
            rc_plain = app.cli_main(
                [
                    '--non-interactive', '--print-config', '--mode', 'storage-only',
                    '--set', 'deployment.project_name=p11proj',
                    '--set', 'database.mode=external',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ],
                environ=env, stdout=out_plain, stderr=err_plain,
            )
            self.assertEqual(rc_plain, 0, err_plain.getvalue())
            self.assertEqual(json.loads(out_plain.getvalue())['values']['database.mode'], 'external')
            with patch('sys.stdout', new_callable=io.StringIO) as sm_plain_out:
                sm.cli([
                    '--non-interactive', '--print-config', '-p', 'p11proj', '--deploy-dir', str(deploy_dir),
                    '--mode', 'storage-only', '--set', 'database.mode=external',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ])
            self.assertEqual(json.loads(sm_plain_out.getvalue())['values']['database.mode'], 'external')

    def test_dl27_external_regen_refuses_empty_target_standalone_print_dry_run_foreign_env_and_reinstall_guards(self):
        storage_model = {
            'services': {
                'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                'rustfs-init': {'image': 'rustfs:1'},
                **upgrade_jobs(),
                'mega2': {'image': 'mega2:1', 'depends_on': {'postgres': {}, 'redis': {}},
                          'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2'}},
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
        }
        megaui_model = {
            'services': {
                **storage_model['services'],
                'website-db-init': {'command': ['/bin/sh', '-ec', legacy_website_db_init_node_wrapper()]},
                'megaui-collab': {'image': 'collab:1'},
                'megaui-next': {'image': 'megaui:1', 'depends_on': ['website-db-init', 'mega2']},
            },
            'volumes': storage_model['volumes'],
        }
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            (tmp / 'megaui.json').write_text(json.dumps(megaui_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            web_f = write_secret(tmp / 'web.dsn', cfg['database.external_megaui_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }

            # Codex R15 P1-1: standalone external --regenerate-secrets with no DSN target or pending WAL
            # refuses ROTATION_TARGET_MISSING instead of falling back to local postgres:5432 and writing postgres.env.
            for extra in ([], ['--dry-run']):
                p_fresh = subprocess.run(
                    [
                        sys.executable, '-I', '-B', str(SECRETS_MGR_PY),
                        '--non-interactive', '--regenerate-secrets',
                        '--deploy-dir', str(deploy_dir), '-p', 'extfresh',
                        '--mode', 'storage-only',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "storage.json"}',
                        *extra,
                    ],
                    cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_fresh.returncode, 2, (extra, p_fresh.stdout, p_fresh.stderr))
                self.assertEqual(json.loads(p_fresh.stderr)['error']['code'], 'ROTATION_TARGET_MISSING')
                self.assertFalse((deploy_dir / 'secrets' / 'extfresh' / 'postgres.env').exists())
                self.assertFalse((deploy_dir / 'secrets' / 'extfresh' / 'mega2.env').exists())

            # Codex R15 P2-1: standalone secrets_mgr.py --print-config --dry-run on populated external RustFS
            # refuses UNMANAGED_VOLUME with empty stdout before emitting preview JSON.
            rustfs_pop = tmp / 'rustfs-standalone-pop'
            (rustfs_pop / 'mega2').mkdir(parents=True)
            (rustfs_pop / 'mega2' / 'obj').write_text('blob', encoding='utf-8')
            p_pc = subprocess.run(
                [
                    sys.executable, '-I', '-B', str(SECRETS_MGR_PY),
                    '--non-interactive', '--deploy-dir', str(deploy_dir), '-p', 'pcdry',
                    '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--set', f'paths.rustfs_dir={rustfs_pop}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--print-config', '--dry-run',
                ],
                cwd=str(_storage_cwd(tmp)), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual((p_pc.returncode, p_pc.stdout), (2, ''), p_pc.stderr)
            self.assertEqual(json.loads(p_pc.stderr)['error']['code'], 'UNMANAGED_VOLUME')

            # Claude R15 P2-1: MANAGED_ENV_FILENAMES filter allows fresh install over a root holding custom.env,
            # AND allows retry after crashing right after FIRST_PUBLISH_TX with custom.env present.
            sec_f1 = deploy_dir / 'secrets' / 'foreignfresh'
            sm.private_root(sec_f1, create=True)
            sm.atomic_write(sec_f1 / 'custom.env', 'CUSTOM_FOREIGN=1\n')
            f1_args = [
                '--non-interactive', '-p', 'foreignfresh', '--mode', 'storage-only',
                '--deploy-dir', str(deploy_dir),
                '--set', 'database.mode=external',
                '--set', f'compose.file={tmp / "storage.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                sm.cli(f1_args)
            self.assertEqual((sec_f1 / 'custom.env').read_text(encoding='utf-8'), 'CUSTOM_FOREIGN=1\n')
            self.assertNotIn('custom.env', sm._read_generation(sec_f1).get('files', []))

            sec_f2 = deploy_dir / 'secrets' / 'foreigncrash'
            sm.private_root(sec_f2, create=True)
            sm.atomic_write(sec_f2 / 'custom.env', 'CUSTOM_FOREIGN=2\n')
            f2_args = [
                '--non-interactive', '-p', 'foreigncrash', '--mode', 'storage-only',
                '--deploy-dir', str(deploy_dir),
                '--set', 'database.mode=external',
                '--set', f'compose.file={tmp / "storage.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            crash_raw_runner = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'orig_raw = sm._write_atomic_raw\n'
                'target_tx = pathlib.Path(sys.argv[2])\n'
                'def crash_after(path, text):\n'
                '    orig_raw(path, text)\n'
                '    if pathlib.Path(path) == target_tx:\n'
                '        os._exit(99)\n'
                'sm._write_atomic_raw = crash_after\n'
                'sm.cli(sys.argv[3:])\n'
            )
            c_f2 = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_raw_runner, str(STAGE), str(sec_f2 / sm.FIRST_PUBLISH_TX), *f2_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(c_f2.returncode, 99, c_f2.stderr)
            self.assertTrue((sec_f2 / sm.FIRST_PUBLISH_TX).exists())
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                sm.cli(f2_args)
            self.assertEqual((sec_f2 / 'custom.env').read_text(encoding='utf-8'), 'CUSTOM_FOREIGN=2\n')
            self.assertNotIn('custom.env', sm._read_generation(sec_f2).get('files', []))
            self.assertFalse((sec_f2 / sm.FIRST_PUBLISH_TX).exists())

            # Claude R15 P2-2: real reinstall crash produces kind == 'reinstall' in PUBLISH_TX, and corrupting
            # that record exercises _reconcile_interrupted_publication's targeted INVALID_PUBLISH_RECORD guards.
            sec_r = deploy_dir / 'secrets' / 'reinstallp22'
            r_storage_args = [
                '--non-interactive', '-p', 'reinstallp22', '--mode', 'storage-only',
                '--deploy-dir', str(deploy_dir),
                '--set', 'database.mode=external',
                '--set', f'compose.file={tmp / "storage.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                sm.cli(r_storage_args)
            r_upgrade_args = [
                '--non-interactive', '-p', 'reinstallp22', '--mode', 'megaui',
                '--deploy-dir', str(deploy_dir),
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=true',
                '--set', f'compose.file={tmp / "megaui.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
                '--secret-file', f'database.external_megaui_url={web_f}',
            ]
            crash_compose_runner = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'orig_atomic = sm.atomic_write\n'
                'target_compose = pathlib.Path(sys.argv[2])\n'
                'def crash_before(path, text):\n'
                '    if pathlib.Path(path) == target_compose:\n'
                '        os._exit(99)\n'
                '    return orig_atomic(path, text)\n'
                'sm.atomic_write = crash_before\n'
                'sm.cli(sys.argv[3:])\n'
            )
            live_compose_r = sec_r / 'deploy-local.compose.yml'
            c_reinst = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_compose_runner, str(STAGE), str(live_compose_r), *r_upgrade_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(c_reinst.returncode, 99, c_reinst.stderr)
            pub_path_r = sec_r / sm.PUBLISH_TX
            pub_orig_text = pub_path_r.read_text(encoding='utf-8')
            pub_orig = json.loads(pub_orig_text)
            self.assertEqual(pub_orig['kind'], 'reinstall')
            snap_gen_path = sec_r / sm.PUBLISH_SNAP_DIR / sm.GENERATION_FILE
            snap_gen_orig = snap_gen_path.read_text(encoding='utf-8')

            for mut_name in ('drop_gen_digest', 'incomplete_snap_gen', 'bad_kind', 'bad_compose_path'):
                with self.subTest(corrupt_reinstall=mut_name):
                    mut = json.loads(pub_orig_text)
                    if mut_name == 'drop_gen_digest':
                        mut['file_digests'].pop(sm.GENERATION_FILE)
                    elif mut_name == 'incomplete_snap_gen':
                        inc = json.loads(snap_gen_orig)
                        inc['complete'] = False
                        inc_txt = json.dumps(inc) + '\n'
                        sm._write_atomic_raw(snap_gen_path, inc_txt)
                        inc_raw = inc_txt.encode('utf-8')
                        mut['file_digests'][sm.GENERATION_FILE] = {
                            'sha256': hashlib.sha256(inc_raw).hexdigest(),
                            'bytes': len(inc_raw),
                        }
                    elif mut_name == 'bad_kind':
                        mut['kind'] = 'bogus'
                    elif mut_name == 'bad_compose_path':
                        mut['compose_path'] = str(sec_r / 'wrong-compose.yml')
                    sm._write_atomic_raw(pub_path_r, json.dumps(mut, sort_keys=True))
                    with self.assertRaisesRegex(sm.Refusal, '^INVALID_PUBLISH_RECORD$'):
                        sm._reconcile_interrupted_publication(sec_r, live_compose_r)
                    sm._write_atomic_raw(snap_gen_path, snap_gen_orig)
                    sm._write_atomic_raw(pub_path_r, pub_orig_text)

            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                sm.cli(r_upgrade_args)
            self.assertTrue((sec_r / 'megaui-next.env').is_file())
            self.assertTrue(sm._read_generation(sec_r).get('complete'))
            self.assertFalse(pub_path_r.exists())

    def test_dl27_linux_and_macos_port_overrides_update_client_urls_and_retained_redis_mega2_dry_run(self):
        # Codex R16 P1 & P2-2 + Claude R16 P2-1
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            web_f = write_secret(tmp / 'web.dsn', cfg['database.external_megaui_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }

            # 1. Codex P1: stock Linux storage-only fixture updates BOTH published ports AND client env URLs.
            lx_storage = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24', 'ports': ['127.0.0.1:15433:5432']},
                    'redis': {'image': 'redis:8.10.1-alpine3.23', 'ports': ['127.0.0.1:16380:6379']},
                    'rustfs': {'image': 'rustfs/rustfs:1.0.7', 'ports': ['127.0.0.1:29000:9000']},
                    'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                    **upgrade_jobs("genedna/mega2:latest"),
                    'mega2': {
                        'image': 'genedna/mega2:latest',
                        'network_mode': 'host',
                        'environment': {
                            'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2',
                            'MEGA_REDIS__URL': 'redis://127.0.0.1:16380',
                            'MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL': 'http://127.0.0.1:29000',
                            'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID': 'rustfs',
                            'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfs_secret',
                        },
                        'command': ['service', 'http', '--host', '127.0.0.1', '-p', '9000'],
                        'healthcheck': {'test': ['CMD', 'curl', '-fsS', 'http://127.0.0.1:9000/api/openapi.json']},
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-redis': {}, 'mega2-rustfs': {}, 'mega2-data': {}},
            }
            (tmp / 'lx-storage.json').write_text(json.dumps(lx_storage), encoding='utf-8')
            out_s, err_s = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                rc_s = app.cli_main(
                    [
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=lxstor',
                        '--set', 'deployment.platform=linux',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "lx-storage.json"}',
                        '--set', 'ports.redis=16381',
                        '--set', 'ports.rustfs_api=29001',
                        '--set', 'ports.mega2_http=19000',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ],
                    environ=env, stdout=out_s, stderr=err_s,
                )
            self.assertEqual(rc_s, 0, err_s.getvalue())
            rend_s = json.loads((deploy_dir / 'secrets' / 'lxstor' / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
            self.assertEqual(rend_s['services']['redis']['ports'], ['127.0.0.1:16381:6379'])
            self.assertEqual(rend_s['services']['rustfs']['ports'], ['127.0.0.1:29001:9000'])
            self.assertEqual(rend_s['services']['mega2']['environment']['MEGA_REDIS__URL'], 'redis://127.0.0.1:16381')
            self.assertEqual(rend_s['services']['mega2']['environment']['MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL'], 'http://127.0.0.1:29001')
            self.assertIn('http://127.0.0.1:19000/api/openapi.json', rend_s['services']['mega2']['healthcheck']['test'])

            # 2. Codex P1: stock Linux megaui fixture updates mega2, megaui-next, and megaui-collab client URLs.
            lx_megaui = json.loads(json.dumps(lx_storage))
            lx_megaui['services']['mega2']['environment'].update({
                'MEGA_OAUTH__WEBSITE_API_BASE_URL': 'http://127.0.0.1:7001',
                'MEGA_OAUTH__ALLOWED_CORS_ORIGINS': 'http://localhost:7001,http://127.0.0.1:7001',
            })
            lx_megaui['services']['megaui-collab'] = {
                'image': 'genedna/megaui-collab:latest',
                'network_mode': 'host',
                'environment': {'MEGA_COLLAB_PORT': '7002', 'MEGA_COLLAB_BIND': '127.0.0.1', 'MEGA_COLLAB_INTERNAL_TOKEN': 'tok',
                                'MEGA_COLLAB_AUTHZ_URL': 'http://127.0.0.1:7001/api/internal/collab/access'},
                'healthcheck': {'test': ['CMD', 'wget', '-qO-', 'http://127.0.0.1:7002/health']},
            }
            lx_megaui['services']['megaui-next'] = {
                'image': 'genedna/megaui:latest',
                'network_mode': 'host',
                'environment': {
                    'DATABASE_URL': 'postgresql://mega2:x@127.0.0.1:15433/megaui',
                    'APP_BASE_URL': 'http://127.0.0.1:7001',
                    'BETTER_AUTH_URL': 'http://127.0.0.1:7001',
                    'BETTER_AUTH_TRUSTED_ORIGINS': 'http://localhost:7001,http://127.0.0.1:7001',
                    'MEGA2_PUBLIC_BASE_URL': 'http://127.0.0.1:9000',
                    'S3_ENDPOINT': 'http://127.0.0.1:29000',
                    'S3_PUBLIC_URL': 'http://127.0.0.1:29000/mega2',
                    'MEGA_COLLAB_INTERNAL_URL': 'http://127.0.0.1:7002',
                    'NEXT_PUBLIC_MEGA_COLLAB_PUBLIC_URL': 'ws://127.0.0.1:7002',
                    'PORT': '7001',
                    'HOSTNAME': '127.0.0.1',
                },
                'healthcheck': {'test': ['CMD-SHELL', "node -e \"fetch('http://127.0.0.1:7001/api/health')\""]},
            }
            (tmp / 'lx-megaui.json').write_text(json.dumps(lx_megaui), encoding='utf-8')
            out_m, err_m = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                rc_m = app.cli_main(
                    [
                        '--non-interactive', '--mode', 'megaui',
                        '--set', 'deployment.project_name=lxui',
                        '--set', 'deployment.platform=linux',
                        '--set', 'database.mode=external',
                        '--set', 'database.external_prebuilt=true',
                        '--set', f'compose.file={tmp / "lx-megaui.json"}',
                        '--set', 'ports.redis=16381',
                        '--set', 'ports.rustfs_api=29001',
                        '--set', 'ports.mega2_http=19000',
                        '--set', 'ports.web=17001',
                        '--set', 'ports.collab=17002',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                        '--secret-file', f'database.external_megaui_url={web_f}',
                    ],
                    environ=env, stdout=out_m, stderr=err_m,
                )
            self.assertEqual(rc_m, 0, err_m.getvalue())
            rend_m = json.loads((deploy_dir / 'secrets' / 'lxui' / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
            m2_env = rend_m['services']['mega2']['environment']
            ui_env = rend_m['services']['megaui-next']['environment']
            cb_env = rend_m['services']['megaui-collab']['environment']
            self.assertEqual(m2_env['MEGA_REDIS__URL'], 'redis://127.0.0.1:16381')
            self.assertEqual(m2_env['MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL'], 'http://127.0.0.1:29001')
            self.assertEqual(m2_env['MEGA_OAUTH__WEBSITE_API_BASE_URL'], 'http://127.0.0.1:17001')
            self.assertEqual(m2_env['MEGA_OAUTH__ALLOWED_CORS_ORIGINS'], 'http://localhost:17001,http://127.0.0.1:17001')
            self.assertEqual(ui_env['MEGA2_PUBLIC_BASE_URL'], 'http://127.0.0.1:19000')
            self.assertEqual(ui_env['APP_BASE_URL'], 'http://127.0.0.1:17001')
            self.assertEqual(ui_env['BETTER_AUTH_URL'], 'http://127.0.0.1:17001')
            self.assertEqual(ui_env['BETTER_AUTH_TRUSTED_ORIGINS'], 'http://localhost:17001,http://127.0.0.1:17001')
            self.assertEqual(ui_env['S3_ENDPOINT'], 'http://127.0.0.1:29001')
            self.assertEqual(ui_env['S3_PUBLIC_URL'], 'http://127.0.0.1:29001/mega2')
            self.assertEqual(ui_env['MEGA_COLLAB_INTERNAL_URL'], 'http://127.0.0.1:17002')
            self.assertEqual(ui_env['NEXT_PUBLIC_MEGA_COLLAB_PUBLIC_URL'], 'ws://127.0.0.1:17002')
            self.assertEqual(ui_env['PORT'], '17001')
            self.assertEqual(cb_env['MEGA_COLLAB_PORT'], '17002')
            self.assertEqual(cb_env['MEGA_COLLAB_AUTHZ_URL'], 'http://127.0.0.1:17001/api/internal/collab/access')
            job = rend_m['services']['mega2-snowflake-cutover']
            self.assertEqual(job['profiles'], ['upgrade'])
            self.assertEqual(job['environment']['MEGA_REDIS__URL'], m2_env['MEGA_REDIS__URL'])
            self.assertEqual(job['env_file'], rend_m['services']['mega2']['env_file'])

            # 2b. macOS OrbStack megaui fixture updates loopback URLs while keeping service DNS intact.
            mac_megaui = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8.10.1-alpine3.23'},
                    'rustfs': {'image': 'rustfs/rustfs:1.0.7', 'ports': ['127.0.0.1:29000:9000']},
                    'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                    **upgrade_jobs("genedna/mega2:latest"),
                    'mega2': {
                        'image': 'genedna/mega2:latest',
                        'ports': ['127.0.0.1:9000:8000'],
                        'environment': {
                            'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2',
                            'MEGA_REDIS__URL': 'redis://redis:6379',
                            'MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL': 'http://rustfs:9000',
                            'MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL': 'http://mega2-rustfs.orb.local:9000',
                            'MEGA_OAUTH__WEBSITE_API_BASE_URL': 'http://megaui-next:7001',
                            'MEGA_OAUTH__ALLOWED_CORS_ORIGINS': 'http://localhost:7001,http://127.0.0.1:7001',
                        },
                        'command': ['service', 'http', '--host', '0.0.0.0', '-p', '8000'],
                    },
                    'megaui-collab': {
                        'image': 'genedna/megaui-collab:latest',
                        'ports': ['127.0.0.1:7002:7002'],
                        'environment': {'MEGA_COLLAB_PORT': '7002', 'MEGA_COLLAB_BIND': '0.0.0.0', 'MEGA_COLLAB_INTERNAL_TOKEN': 'tok'},
                    },
                    'megaui-next': {
                        'image': 'genedna/megaui:latest',
                        'ports': ['127.0.0.1:7001:7001'],
                        'environment': {
                            'DATABASE_URL': 'postgresql://mega2:x@postgres:5432/megaui',
                            'APP_BASE_URL': 'http://127.0.0.1:7001',
                            'BETTER_AUTH_URL': 'http://127.0.0.1:7001',
                            'BETTER_AUTH_TRUSTED_ORIGINS': 'http://localhost:7001,http://127.0.0.1:7001',
                            'MEGA2_PUBLIC_BASE_URL': 'http://mega2:8000',
                            'S3_ENDPOINT': 'http://rustfs:9000',
                            'S3_PUBLIC_URL': 'http://mega2-rustfs.orb.local:9000/mega2',
                            'MEGA_COLLAB_INTERNAL_URL': 'http://megaui-collab:7002',
                            'NEXT_PUBLIC_MEGA_COLLAB_PUBLIC_URL': 'ws://127.0.0.1:7002',
                            'PORT': '7001',
                        },
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-redis': {}, 'mega2-rustfs': {}, 'mega2-data': {}},
            }
            (tmp / 'mac-megaui.json').write_text(json.dumps(mac_megaui), encoding='utf-8')
            out_mac, err_mac = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                rc_mac = app.cli_main(
                    [
                        '--non-interactive', '--mode', 'megaui',
                        '--set', 'deployment.project_name=macui',
                        '--set', 'deployment.platform=macos',
                        '--set', 'database.mode=external',
                        '--set', 'database.external_prebuilt=true',
                        '--set', f'compose.file={tmp / "mac-megaui.json"}',
                        '--set', 'ports.web=17001',
                        '--set', 'ports.collab=17002',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                        '--secret-file', f'database.external_megaui_url={web_f}',
                    ],
                    environ=env, stdout=out_mac, stderr=err_mac,
                )
            self.assertEqual(rc_mac, 0, err_mac.getvalue())
            rend_mac = json.loads((deploy_dir / 'secrets' / 'macui' / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
            mac_ui_env = rend_mac['services']['megaui-next']['environment']
            self.assertEqual(mac_ui_env['APP_BASE_URL'], 'http://127.0.0.1:17001')
            self.assertEqual(mac_ui_env['BETTER_AUTH_URL'], 'http://127.0.0.1:17001')
            self.assertEqual(mac_ui_env['BETTER_AUTH_TRUSTED_ORIGINS'], 'http://localhost:17001,http://127.0.0.1:17001')
            self.assertEqual(rend_mac['services']['mega2']['environment']['MEGA_OAUTH__ALLOWED_CORS_ORIGINS'], 'http://localhost:17001,http://127.0.0.1:17001')
            self.assertEqual(mac_ui_env['NEXT_PUBLIC_MEGA_COLLAB_PUBLIC_URL'], 'ws://127.0.0.1:17002')
            self.assertEqual(mac_ui_env['MEGA2_PUBLIC_BASE_URL'], 'http://mega2:8000')
            self.assertEqual(mac_ui_env['S3_PUBLIC_URL'], 'http://mega2-rustfs.orb.local:9000/mega2')
            self.assertEqual(rend_mac['services']['mega2']['environment']['MEGA_REDIS__URL'], 'redis://redis:6379')

            # 3. Codex P2-2: populated paths.redis_dir & paths.mega2_data_dir refuse UNMANAGED_VOLUME in external --dry-run (parity with install).
            write_psql_stub(bindir / 'psql')
            for bind_key, bind_sub in (('paths.redis_dir', 'redis-data'), ('paths.mega2_data_dir', 'mega2-data')):
                bind_dir = tmp / 'binds' / bind_sub
                bind_dir.mkdir(parents=True, mode=0o700)
                (bind_dir / 'sentinel.dat').write_text('occupied', encoding='utf-8')
                out_bd, err_bd = io.StringIO(), io.StringIO()
                prev_bd_cwd = os.getcwd()
                os.chdir(_storage_cwd(tmp, 'lx-storage.json'))
                try:
                    with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                        rc_bd = app.cli_main(
                            [
                                '--non-interactive', '--dry-run', '--mode', 'storage-only',
                                '--set', f'deployment.project_name=ext{bind_sub}',
                                '--set', 'database.mode=external',
                                '--set', f'{bind_key}={bind_dir}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                            ],
                            environ=env, stdout=out_bd, stderr=err_bd,
                        )
                    self.assertEqual(rc_bd, 2)
                    self.assertEqual(json.loads(err_bd.getvalue())['error']['code'], 'UNMANAGED_VOLUME')
                    with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                        with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                            sm.cli(
                                [
                                    '--non-interactive', '--dry-run', '-p', f'sm{bind_sub}',
                                    '--deploy-dir', str(deploy_dir), '--mode', 'storage-only',
                                    '--set', 'database.mode=external',
                                    '--set', f'{bind_key}={bind_dir}',
                                    '--secret-file', f'database.external_mega2_url={app_f}',
                                    '--secret-file', f'database.external_admin_url={adm_f}',
                                ]
                            )
                finally:
                    os.chdir(prev_bd_cwd)

            # 4. Claude R16 P2-1: local mode malformed postgres.env + standalone --print-config --dry-run succeeds (rc 0).
            bad_local = deploy_dir / 'secrets' / 'badlocal'
            bad_local.mkdir(parents=True, mode=0o700)
            (bad_local / 'postgres.env').write_text('NOT_AN_ENV_LINE\n', encoding='utf-8')
            (bad_local / 'postgres.env').chmod(0o600)
            pc_local = subprocess.run(
                [
                    sys.executable, '-I', '-B',
                    str(STAGE / 'scripts' / 'deploy_local' / 'py' / 'secrets_mgr.py'),
                    '--non-interactive', '--print-config', '--dry-run',
                    '-p', 'badlocal', '--deploy-dir', str(deploy_dir), '--mode', 'storage-only',
                ],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(pc_local.returncode, 0, pc_local.stderr)
            self.assertEqual(json.loads(pc_local.stdout)['values']['deployment.project_name'], 'badlocal')

    def test_dl27_external_stage_crash_reclaims_credentials_across_retry_and_rotation(self):
        # Codex R16 P2-3: os._exit(91) right after publish(stage_path, env_full) leaves zero abandoned
        # staging credentials after either retry or rotation, while preserving unrelated directories.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            pw_state = tmp / 'cur.pw'
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }
            sec_root = deploy_dir / 'secrets' / 'stagecrash'
            crash_stage_runner = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'orig_publish = sm.publish\n'
                'def crash_after_stage(root_arg, env_arg, *a, **kw):\n'
                '    orig_publish(root_arg, env_arg, *a, **kw)\n'
                '    if pathlib.Path(root_arg).name == sm.EXTERNAL_STAGE_DIR:\n'
                '        os._exit(91)\n'
                'sm.publish = crash_after_stage\n'
                'sm.cli(sys.argv[2:])\n'
            )
            base_args = [
                '--non-interactive', '-p', 'stagecrash', '--deploy-dir', str(deploy_dir),
                '--mode', 'storage-only', '--set', 'database.mode=external',
                '--set', f'compose.file={tmp / "storage.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            # Seed an initial complete install first so we can test rotation after a reinstall stage crash.
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                sm.cli(base_args)
            unrel_dir = sec_root / 'unrelated-dir'
            unrel_dir.mkdir(mode=0o700)
            (unrel_dir / 'keep.txt').write_text('do-not-delete', encoding='utf-8')

            crashed = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_stage_runner, str(STAGE), *base_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(crashed.returncode, 91, crashed.stderr)
            stage_dir = sec_root / sm.EXTERNAL_STAGE_DIR
            self.assertTrue(stage_dir.is_dir())
            self.assertTrue((stage_dir / 'rustfs.env').is_file())

            # Rotate immediately after the staging crash -> abandoned stage dir is reclaimed, unrelated dir preserved.
            app_rot_f = write_secret(tmp / 'app-rot.dsn', cfg['database.external_mega2_url'])
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                sm.cli([
                    '--non-interactive', '-p', 'stagecrash', '--deploy-dir', str(deploy_dir),
                    '--mode', 'storage-only', '--regenerate-secrets', '--set', 'database.mode=external',
                    '--secret-file', f'database.external_mega2_url={app_rot_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ])
            self.assertFalse(stage_dir.exists())
            self.assertFalse(any(p.name.startswith('.dl-stage-') for p in sec_root.iterdir()))
            self.assertEqual((unrel_dir / 'keep.txt').read_text(encoding='utf-8'), 'do-not-delete')

            # Crash during fresh-install staging on stagecrash2, then recover cleanly via retry install.
            sec_root2 = deploy_dir / 'secrets' / 'stagecrash2'
            sec_root2.mkdir(parents=True, mode=0o700)
            unrel_dir2 = sec_root2 / 'unrelated-dir'
            unrel_dir2.mkdir(mode=0o700)
            (unrel_dir2 / 'keep.txt').write_text('do-not-delete', encoding='utf-8')
            base2_args = [
                '--non-interactive', '-p', 'stagecrash2', '--deploy-dir', str(deploy_dir),
                '--mode', 'storage-only', '--set', 'database.mode=external',
                '--set', f'compose.file={tmp / "storage.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            crashed2 = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_stage_runner, str(STAGE), *base2_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(crashed2.returncode, 91, crashed2.stderr)
            stage_dir2 = sec_root2 / sm.EXTERNAL_STAGE_DIR
            self.assertTrue(stage_dir2.is_dir())
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                sm.cli(base2_args)
            self.assertFalse(stage_dir2.exists())
            self.assertFalse(any(p.name.startswith('.dl-stage-') for p in sec_root2.iterdir()))
            self.assertEqual((unrel_dir2 / 'keep.txt').read_text(encoding='utf-8'), 'do-not-delete')

            # Codex R19 P1-1: crash INSIDE candidate publish() leaving nested .external-stage.pending/.publish-stage.pending/
            # must clean up cleanly without ENOTEMPTY on BOTH retry and rotation, and symlink outer stage must never be descended.
            crash_nested_runner = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'live_root = pathlib.Path(sys.argv[2])\n'
                'target_gen = live_root / sm.EXTERNAL_STAGE_DIR / sm.GENERATION_FILE\n'
                'orig_atomic = sm.atomic_write\n'
                'def crash_nested(path, text):\n'
                '    if pathlib.Path(path) == target_gen and "\\"complete\\": false" in text:\n'
                '        os._exit(91)\n'
                '    return orig_atomic(path, text)\n'
                'sm.atomic_write = crash_nested\n'
                'sm.cli(sys.argv[3:])\n'
            )
            for label_n, use_rot in (('retry', False), ('rotation', True)):
                with self.subTest(nested_stage_cleanup=label_n):
                    cur_pw = sm.unquote(sm.urlsplit(sm.read_env(sec_root / 'mega2.env')['MEGA_DATABASE__DB_URL']).password)
                    u_parts = sm.urlsplit(cfg['database.external_mega2_url'])
                    cur_netloc = f'{u_parts.username}:{sm.quote(cur_pw, safe="")}@{u_parts.hostname}:{u_parts.port}' if u_parts.port else f'{u_parts.username}:{sm.quote(cur_pw, safe="")}@{u_parts.hostname}'
                    cur_app_f = write_secret(tmp / f'cur-app-{label_n}.dsn', sm.urlunsplit((u_parts.scheme, cur_netloc, u_parts.path, u_parts.query, '')))
                    cur_base_args = [
                        '--non-interactive', '-p', 'stagecrash', '--deploy-dir', str(deploy_dir),
                        '--mode', 'storage-only', '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "storage.json"}',
                        '--secret-file', f'database.external_mega2_url={cur_app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ]
                    recovery_args = (
                        [
                            '--non-interactive', '-p', 'stagecrash', '--deploy-dir', str(deploy_dir),
                            '--mode', 'storage-only', '--regenerate-secrets', '--set', 'database.mode=external',
                            '--secret-file', f'database.external_mega2_url={cur_app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ]
                        if use_rot
                        else cur_base_args
                    )
                    c_nest = subprocess.run(
                        [sys.executable, '-I', '-B', '-c', crash_nested_runner, str(STAGE), str(sec_root), *cur_base_args],
                        env=env, capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(c_nest.returncode, 91, c_nest.stderr)
                    self.assertTrue((stage_dir / sm.PUBLISH_LIVE_STAGE_DIR).is_dir())
                    self.assertTrue((stage_dir / sm.PUBLISH_LIVE_STAGE_DIR / 'rustfs.env').is_file())
                    with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                        sm.cli(recovery_args)
                    self.assertFalse(stage_dir.exists())
                    self.assertEqual((unrel_dir / 'keep.txt').read_text(encoding='utf-8'), 'do-not-delete')

            # Outer .external-stage.pending symlink must be unlinked without touching the symlink target directory.
            sym_target = tmp / 'sym-outer-target'
            sym_target.mkdir(mode=0o700)
            (sym_target / 'victim.txt').write_text('untouched', encoding='utf-8')
            os.symlink(str(sym_target), sec_root / sm.EXTERNAL_STAGE_DIR)
            sm._cleanup_external_stage(sec_root)
            self.assertFalse(os.path.lexists(sec_root / sm.EXTERNAL_STAGE_DIR))
            self.assertEqual((sym_target / 'victim.txt').read_text(encoding='utf-8'), 'untouched')

    def test_dl27_live_publish_crash_reclaims_temps_single_dry_run_probe_and_storage_only_drops_web(self):
        # Claude R17 P2-1 (kills M11): external_compose with storage-only plan drops megaui services from a megaui-shaped model.
        megaui_shaped = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {
                    'image': 'mega2:1',
                    'depends_on': ['postgres', 'redis', 'rustfs-init'],
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                },
                'website-db-init': {'image': 'dbinit:1', 'command': ['sh', '-ec', "node -e \"datname = 'megaui' CREATE DATABASE megaui\""]},
                'megaui-collab': {'image': 'collab:1'},
                'megaui-next': {'image': 'web:1'},
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
        }
        storage_plan = sm.external_plan(config(), 'storage-only')
        storage_env = sm.external_env(storage_plan, {})
        filtered_storage = compose_gen.external_compose(megaui_shaped, Path('/tmp/proj-m11'), storage_plan, storage_env, project='proj-m11')
        for web_svc in ('postgres', 'website-db-init', 'megaui-collab', 'megaui-next'):
            self.assertNotIn(web_svc, filtered_storage['services'])
        self.assertEqual(set(filtered_storage['services']), {'redis', 'rustfs', 'rustfs-init', 'mega2'})

        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            psql_log = tmp / 'psql.calls'
            write_psql_stub(bindir / 'psql', log=psql_log, log_style='user', include_engine_on_megaui=False)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }
            sec_root = deploy_dir / 'secrets' / 'livecrash'
            base_args = [
                '--non-interactive', '-p', 'livecrash', '--deploy-dir', str(deploy_dir),
                '--mode', 'storage-only', '--set', 'database.mode=external',
                '--set', f'compose.file={tmp / "storage.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]

            # 1. Codex R17 P2-1: os._exit(91) inside live publish() right before writing incomplete .generation.json
            # (after staging env payloads) leaves zero stray tmp* credential files under sec_root after retry,
            # while preserving unrelated files in sec_root.
            sec_root.mkdir(parents=True, mode=0o700)
            keep_note = sec_root / 'unrelated-note.txt'
            keep_note.write_text('keep-unrelated', encoding='utf-8')
            crash_live_pub = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'live_root = pathlib.Path(sys.argv[2])\n'
                'orig_atomic = sm.atomic_write\n'
                'def crash_before_incomplete_gen(path, text):\n'
                '    p = pathlib.Path(path)\n'
                '    if p == live_root / sm.GENERATION_FILE and "\\"complete\\": false" in text:\n'
                '        os._exit(91)\n'
                '    return orig_atomic(path, text)\n'
                'sm.atomic_write = crash_before_incomplete_gen\n'
                'sm.cli(sys.argv[3:])\n'
            )
            c_pub = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_live_pub, str(STAGE), str(sec_root), *base_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(c_pub.returncode, 91, c_pub.stderr)
            self.assertTrue((sec_root / sm.PUBLISH_LIVE_STAGE_DIR).is_dir())
            self.assertFalse(any(p.name.startswith('tmp') for p in sec_root.iterdir()))

            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                sm.cli(base_args)
            self.assertFalse((sec_root / sm.PUBLISH_LIVE_STAGE_DIR).exists())
            stray = [p.name for p in sec_root.iterdir() if p.name.startswith('tmp')]
            self.assertEqual(stray, [])
            self.assertEqual(keep_note.read_text(encoding='utf-8'), 'keep-unrelated')

            # 2. Codex R17 P2-2: standalone external --dry-run (without --print-config) executes verify_external once (2 probes),
            # not twice (4 probes), and emits redacted JSON once.
            psql_log.write_text('', encoding='utf-8')
            dry_proc = subprocess.run(
                [
                    sys.executable, '-I', '-B', str(SECRETS_MGR_PY),
                    '--non-interactive', '--dry-run', '-p', 'livecrash', '--deploy-dir', str(deploy_dir),
                    '--mode', 'storage-only', '--set', 'database.mode=external',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ],
                cwd=str(_storage_cwd(tmp)), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(dry_proc.returncode, 0, dry_proc.stderr)
            self.assertEqual(_probe_log_lines(psql_log, 'user'), ['control', 'app'])
            self.assertTrue(json.loads(dry_proc.stdout)['values']['deployment.dry_run'])

    def test_dl27_restore_second_crash_reclaims_temps_and_sslmode_fill_in_published(self):
        # 1. Codex R18 P2-1: os._exit(91) inside recovery _restore_live_generation right before os.replace
        # onto sec_root/'mega2.env' leaves zero stray tmp* or .restore-live.stage files after retry, preserving unrelated files.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            megaui_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1', 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'}},
                    'website-db-init': {'image': 'dbinit:1', 'command': ['sh', '-ec', "node -e \"datname = 'megaui' CREATE DATABASE megaui\""]},
                    'megaui-collab': {'image': 'collab:1'},
                    'megaui-next': {'image': 'web:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            (tmp / 'megaui.json').write_text(json.dumps(megaui_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            web_f = write_secret(tmp / 'web.dsn', cfg['database.external_megaui_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }
            sec_args = [
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            with patch.dict(os.environ, env, clear=False):
                sm.cli(['--non-interactive', '-p', 'rstcrash', '--deploy-dir', str(deploy_dir), '--mode', 'storage-only', '--set', 'database.mode=external', '--set', f'compose.file={tmp / "storage.json"}', *sec_args])
            sec_root = deploy_dir / 'secrets' / 'rstcrash'
            unrel_file = sec_root / 'unrelated-user.note'
            unrel_file.write_text('preserve-me', encoding='utf-8')
            pre_names = {p.name for p in sec_root.iterdir() if p.name != 'install.lock'}

            upgrade_args = [
                '--non-interactive', '-p', 'rstcrash', '--deploy-dir', str(deploy_dir), '--mode', 'megaui',
                '--set', 'database.mode=external', '--set', 'database.external_prebuilt=true',
                '--set', f'compose.file={tmp / "megaui.json"}', *sec_args,
                '--secret-file', f'database.external_megaui_url={web_f}',
            ]
            crash_compose_runner = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'orig_atomic = sm.atomic_write\n'
                'target_compose = pathlib.Path(sys.argv[2])\n'
                'def crash_before(path, text):\n'
                '    if pathlib.Path(path) == target_compose:\n'
                '        os._exit(99)\n'
                '    return orig_atomic(path, text)\n'
                'sm.atomic_write = crash_before\n'
                'sm.cli(sys.argv[3:])\n'
            )
            c1 = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_compose_runner, str(STAGE), str(sec_root / 'deploy-local.compose.yml'), *upgrade_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(c1.returncode, 99, c1.stderr)
            self.assertTrue((sec_root / sm.PUBLISH_TX).exists())

            crash_restore_runner = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'target_env = pathlib.Path(sys.argv[2]) / "mega2.env"\n'
                'orig_replace = sm.os.replace\n'
                'def crash_before_replace(src, dst):\n'
                '    if pathlib.Path(dst) == target_env and pathlib.Path(src).parent.name == sm.RESTORE_STAGE_DIR:\n'
                '        os._exit(91)\n'
                '    return orig_replace(src, dst)\n'
                'sm.os.replace = crash_before_replace\n'
                'sm.cli(sys.argv[3:])\n'
            )
            c2 = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_restore_runner, str(STAGE), str(sec_root), *upgrade_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(c2.returncode, 91, c2.stderr)
            self.assertTrue((sec_root / sm.RESTORE_STAGE_DIR).is_dir())
            self.assertFalse(any(p.name.startswith('tmp') for p in sec_root.iterdir()))

            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                sm.cli(upgrade_args)
            self.assertFalse((sec_root / sm.RESTORE_STAGE_DIR).exists())
            self.assertFalse(any(p.name.startswith('tmp') for p in sec_root.iterdir()))
            post_names = {p.name for p in sec_root.iterdir() if p.name != 'install.lock'}
            self.assertEqual(
                post_names - pre_names,
                {'megaui-next.env', 'megaui-collab.env'},
            )
            self.assertEqual(unrel_file.read_text(encoding='utf-8'), 'preserve-me')

            # Claude R19 P2-2: planted/leftover .restore-live.stage is also reclaimed on both straight-to-commit install
            # and external rotation runs (kills N5/N6), and failed in-process _restore_live_generation resets
            # _RESTORE_STAGE_TLS.root_and_stage cleanly (kills N7).
            leftover_stage = sec_root / sm.RESTORE_STAGE_DIR
            leftover_stage.mkdir(mode=0o700)
            (leftover_stage / 'stale2.env').write_text('K=V2\n', encoding='utf-8')
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                sm.cli(upgrade_args)
            self.assertFalse(leftover_stage.exists())

            leftover_stage.mkdir(mode=0o700)
            (leftover_stage / 'stale.env').write_text('K=V\n', encoding='utf-8')
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                sm.cli([
                    '--non-interactive', '-p', 'rstcrash', '--deploy-dir', str(deploy_dir),
                    '--mode', 'megaui', '--regenerate-secrets', '--set', 'database.mode=external',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ])
            self.assertFalse(leftover_stage.exists())

            tls_root = tmp / 'tls-reset-root'
            tls_root.mkdir(mode=0o700)
            (tls_root / sm.GENERATION_FILE).write_text('{"version":1,"complete":true,"files":["mega2.env"]}', encoding='utf-8')
            (tls_root / sm.GENERATION_FILE).chmod(0o600)
            with patch.object(sm, 'atomic_write', side_effect=OSError('injected restore write error')):
                with self.assertRaises(OSError):
                    sm._restore_live_generation(tls_root, tls_root / 'deploy-local.compose.yml', {tls_root / 'mega2.env': 'K=1\n'})
            self.assertIsNone(getattr(sm._RESTORE_STAGE_TLS, 'root_and_stage', None))
            sm.atomic_write(tls_root / 'post-error.env', 'OK=1\n')
            self.assertFalse((tls_root / sm.RESTORE_STAGE_DIR).exists())

        # 2. Claude R18 P2-1 (kills M19): database.sslmode fills into published plan URLs and env when absent.
        no_ssl_vals = {
            'deployment.mode': 'megaui',
            'database.mode': 'external',
            'database.external_prebuilt': True,
            'database.sslmode': 'verify-full',
            'database.external_mega2_url': 'postgresql://app:p%40ss@pg.invalid/a?application_name=a%20b',
            'database.external_admin_url': 'postgresql://ctl:c@pg.invalid/postgres',
            'database.external_megaui_url': 'postgresql://web:w@pg.invalid/web',
        }
        filled_plan = sm.external_plan(no_ssl_vals, 'megaui')
        self.assertTrue(filled_plan['urls']['admin'].endswith('?sslmode=verify-full'))
        self.assertTrue(filled_plan['urls']['mega2'].endswith('?application_name=a%20b&sslmode=verify-full'))
        self.assertTrue(filled_plan['urls']['megaui'].endswith('?sslmode=verify-full'))
        filled_env = sm.external_env(filled_plan, {})
        self.assertTrue(filled_env['mega2']['MEGA_DATABASE__DB_URL'].endswith('&sslmode=verify-full'))
        self.assertTrue(filled_env['megaui-next']['DATABASE_URL'].endswith('?sslmode=verify-full'))

    def test_dl27_codex_r19_p2_fresh_probe_wal_print_dry_and_claude_p2_guards(self):
        # 1. Codex R19 P2-1 & P2-2 + Claude R19 P2-2:
        #    - Pending WAL does NOT bypass external_plan or --print-config --dry-run refusal (public & standalone CLI).
        #    - Fresh AND retained --dry-run run verify_external (psql) ONCE with zero writes (and refuse PSQL_NOT_FOUND when missing).
        #    - Non-zero `docker compose up -d --wait` maps to COMPOSE_UP_FAILED with complete published generation preserved.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            empty_bin = tmp / 'empty-bin'
            empty_bin.mkdir()
            psql_log = tmp / 'psql.calls'
            write_psql_stub(bindir / 'psql', log=psql_log, log_style='user', rotation_auth=True)
            up_fail_flag = tmp / 'fail-up'
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            write_authority_docker_stub(bindir / 'docker')
            # Symlink essential utilities for empty_bin (sh/python3) without exposing host psql.
            sys_path = '/bin:/usr/bin:/usr/sbin'
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])

            # A. Codex R19 P2-1: WAL present must NOT suppress external_plan (missing mega2_url) or combined --print-config --dry-run refusal.
            wal_dep = tmp / 'wal-print-dep'
            wal_sec = wal_dep / 'secrets' / 'alpha'
            wal_sec.mkdir(parents=True, mode=0o700)
            sm.atomic_write(wal_sec / sm.WAL, '{}')
            wal_env = {'PATH': f'{bindir}:{sys_path}', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(wal_dep)}
            # Missing external_mega2_url with --print-config and --print-config --dry-run must refuse EXTERNAL_PG_MISSING_MEGA2_URL.
            for wal_extra in (['--print-config'], ['--print-config', '--dry-run']):
                out_w1, err_w1 = io.StringIO(), io.StringIO()
                rc_w1 = app.cli_main(
                    [
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=alpha',
                        '--set', 'database.mode=external',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                        *wal_extra,
                    ],
                    environ=wal_env, stdout=out_w1, stderr=err_w1,
                )
                self.assertEqual(rc_w1, 2, wal_extra)
                self.assertEqual(json.loads(err_w1.getvalue())['error']['code'], 'EXTERNAL_PG_MISSING_MEGA2_URL')
                with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_MISSING_MEGA2_URL$'):
                    sm.cli([
                        '--non-interactive', '-p', 'alpha', '--deploy-dir', str(wal_dep),
                        '--mode', 'storage-only', '--set', 'database.mode=external',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                        *wal_extra,
                    ])
            # Valid admin + mega2 URLs + WAL + --print-config --dry-run refuses EXTERNAL_PG_STATE_CONFLICT via both public & standalone CLI.
            out_w2, err_w2 = io.StringIO(), io.StringIO()
            rc_w2 = app.cli_main(
                [
                    '--non-interactive', '--mode', 'storage-only',
                    '--set', 'deployment.project_name=alpha',
                    '--set', 'database.mode=external',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--print-config', '--dry-run',
                ],
                environ=wal_env, stdout=out_w2, stderr=err_w2,
            )
            self.assertEqual(rc_w2, 2)
            self.assertEqual(json.loads(err_w2.getvalue())['error']['code'], 'EXTERNAL_PG_STATE_CONFLICT')
            with patch.dict(os.environ, wal_env, clear=False), \
                    self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_STATE_CONFLICT$'):
                sm.cli([
                    '--non-interactive', '-p', 'alpha', '--deploy-dir', str(wal_dep),
                    '--mode', 'storage-only', '--set', 'database.mode=external',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--print-config', '--dry-run',
                ])
            # Intentional rotation recovery preview (--regenerate-secrets --dry-run) remains separate and unaffected.
            rot_env_map = sm.external_env(sm.external_plan(cfg, 'storage-only'), {})
            sm.publish(wal_sec, rot_env_map)
            rot_role, rot_ext, _ = sm._dsn_target_identity(cfg['database.external_mega2_url'])
            rot_targets = sm.rotation_targets(wal_sec, rot_role, rot_ext)
            sm.atomic_write(wal_sec / sm.WAL, json.dumps({
                'version': 1, 'external': rot_ext, 'role': rot_role, 'pending_new_secret': '11' * 32,
                'tx_id': '11' * 16, 'stage': 'pre-alter',
                'old_secret_ref': sorted(f'{n}:{k}' for n, k in rot_targets),
            }))
            with patch.dict(os.environ, {'PATH': f'{bindir}:{sys_path}'}, clear=False):
                out_rot, err_rot = io.StringIO(), io.StringIO()
                rc_rot = app.cli_main(
                    [
                        '--non-interactive', '--mode', 'storage-only', '--regenerate-secrets', '--dry-run',
                        '--set', 'deployment.project_name=alpha',
                    ],
                    environ=wal_env, stdout=out_rot, stderr=err_rot,
                )
                self.assertEqual(rc_rot, 0, err_rot.getvalue())

            # B. Codex R19 P2-2: fresh-root --dry-run checks psql (PSQL_NOT_FOUND without psql, 1x verify_external with psql, zero writes),
            # and retained-root --dry-run also checks psql once with zero writes across both app.py and standalone sm.cli.
            fresh_dep = tmp / 'fresh-probe-dep'
            no_psql_env = {'PATH': str(empty_bin), 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(fresh_dep)}
            fresh_args = [
                '--non-interactive', '--mode', 'storage-only',
                '--set', 'deployment.project_name=freshp',
                '--set', 'database.mode=external',
                '--secret-file', f'database.external_admin_url={adm_f}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--dry-run',
            ]
            # Empty PATH fixture regardless of which system directories contain psql.
            with patch.dict(os.environ, no_psql_env, clear=False):
                out_np, err_np = io.StringIO(), io.StringIO()
                rc_np = app.cli_main(fresh_args, environ=no_psql_env, stdout=out_np, stderr=err_np)
                self.assertEqual(rc_np, 2)
                self.assertEqual(json.loads(err_np.getvalue())['error']['code'], 'PSQL_NOT_FOUND')
                self.assertFalse(fresh_dep.exists())
                with self.assertRaises(sm.Refusal) as np_ctx:
                    sm.cli([
                        '--non-interactive', '-p', 'freshp', '--deploy-dir', str(fresh_dep),
                        '--mode', 'storage-only', '--set', 'database.mode=external',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--dry-run',
                    ])
                self.assertEqual(np_ctx.exception.code, 'PSQL_NOT_FOUND')
                self.assertFalse(fresh_dep.exists())

            with_psql_env = {'PATH': f'{bindir}:{sys_path}', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(fresh_dep)}
            prev_fp_cwd = os.getcwd()
            os.chdir(_storage_cwd(tmp))
            try:
                with patch.dict(os.environ, with_psql_env, clear=False):
                    psql_log.write_text('', encoding='utf-8')
                    out_fp, err_fp = io.StringIO(), io.StringIO()
                    rc_fp = app.cli_main(fresh_args, environ=with_psql_env, stdout=out_fp, stderr=err_fp)
                    self.assertEqual(rc_fp, 0, err_fp.getvalue())
                    self.assertEqual(_probe_log_lines(psql_log, 'user'), ['control', 'app'])
                    self.assertFalse(fresh_dep.exists())

                    psql_log.write_text('', encoding='utf-8')
                    with patch('sys.stdout', new_callable=io.StringIO):
                        sm.cli([
                            '--non-interactive', '-p', 'freshp', '--deploy-dir', str(fresh_dep),
                            '--mode', 'storage-only', '--set', 'database.mode=external',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--dry-run',
                        ])
                    self.assertEqual(_probe_log_lines(psql_log, 'user'), ['control', 'app'])
                    self.assertFalse(fresh_dep.exists())

                    # Install once to create retained root, then verify retained --dry-run runs verify_external ONCE across both CLIs.
                    live_args = [
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=freshp',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "storage.json"}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                    ]
                    out_li, err_li = io.StringIO(), io.StringIO()
                    self.assertEqual(app.cli_main(live_args, environ=with_psql_env, stdout=out_li, stderr=err_li), 0, err_li.getvalue())
                    ret_sec = fresh_dep / 'secrets' / 'freshp'
                    before_ret = _credential_snapshot(ret_sec)

                    for entry in ('app', 'sm'):
                        psql_log.write_text('', encoding='utf-8')
                        if entry == 'app':
                            out_r, err_r = io.StringIO(), io.StringIO()
                            self.assertEqual(app.cli_main(fresh_args, environ=with_psql_env, stdout=out_r, stderr=err_r), 0, err_r.getvalue())
                        else:
                            with patch('sys.stdout', new_callable=io.StringIO):
                                sm.cli([
                                    '--non-interactive', '-p', 'freshp', '--deploy-dir', str(fresh_dep),
                                    '--mode', 'storage-only', '--set', 'database.mode=external',
                                    '--secret-file', f'database.external_admin_url={adm_f}',
                                    '--secret-file', f'database.external_mega2_url={app_f}',
                                    '--dry-run',
                                ])
                        self.assertEqual(_probe_log_lines(psql_log, 'user'), ['control', 'app'])
                        self.assertEqual(_credential_snapshot(ret_sec), before_ret)
            finally:
                os.chdir(prev_fp_cwd)

            # C. Claude R19 P2-2: non-zero `docker compose up -d --wait` maps to COMPOSE_UP_FAILED with complete generation preserved.
            up_fail_flag.write_text('1', encoding='utf-8')
            up_dep = tmp / 'upfail-dep'
            up_env = {'PATH': f'{bindir}:{sys_path}', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(up_dep)}
            up_env['MEGA2_LOCAL_AUTHORITY_DIR'] = str(tmp / 'local-authority')
            up_proc = subprocess.run(
                [
                    str(SCRIPT), '--non-interactive', '--mode', 'storage-only',
                    '--set', 'deployment.project_name=upfail',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={tmp / "storage.json"}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                ],
                cwd=str(STAGE), env=up_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(up_proc.returncode, 2)
            self.assertEqual(json.loads(up_proc.stderr)['error']['code'], 'COMPOSE_UP_FAILED')
            self.assertTrue(sm.external_generation_complete(up_dep / 'secrets' / 'upfail', 'storage-only'))

        # 2. Claude R19 P2-1 (kills X18): compose_gen.external_compose refuses INVALID_DATABASE_NAME on crafted business DB name.
        bad_plan = sm.external_plan(config(), 'megaui')
        bad_plan['business']['megaui'] = (bad_plan['business']['megaui'][0], 'x"; rm -rf /')
        bad_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                'mega2': {'image': 'mega2:1'},
                'website-db-init': {'image': 'dbinit:1', 'command': ['sh', '-ec', "node -e \"datname = 'megaui'\""]},
                'megaui-collab': {'image': 'collab:1'},
                'megaui-next': {'image': 'web:1'},
            },
        }
        with self.assertRaisesRegex(sm.Refusal, '^INVALID_DATABASE_NAME$'):
            compose_gen.external_compose(bad_model, Path('/tmp/proj-x18'), bad_plan, {}, project='proj-x18')

    def test_dl27_r21_dry_run_migrator_state_conflict_and_symlink_guards(self):
        # Codex R20 P2-2 + Claude R20 P2-1 + Claude R20 P2-2:
        # 1. External --dry-run enforces mega2-migrator credentials with 0 docker calls on stock/JSON/YAML compose and probes each enabled identity once.
        # 2. Real install refuses EXTERNAL_PG_STATE_CONFLICT before psql when postgres.env or WAL exists.
        # 3. Symlinked secrets/<project> external --dry-run refuses UNSAFE_PATH with 0 psql calls across app.cli_main and sm.cli.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            psql_log = tmp / 'psql.calls'
            docker_log = tmp / 'docker.calls'
            write_psql_stub(bindir / 'psql', log=psql_log, log_style='user', fail_engine=tmp / 'fail-engine')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            migrator_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                    'mega2-migrator': {'image': 'mega2-migrator:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            storage_model = {
                'services': {k: v for k, v in migrator_model['services'].items() if k != 'mega2-migrator'},
                'volumes': dict(migrator_model['volumes']),
            }
            (tmp / 'migrator.json').write_text(json.dumps(migrator_model), encoding='utf-8')
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            mig_f = write_secret(tmp / 'mig.dsn', cfg['database.external_mega2_migrator_url'])

            dep1 = tmp / 'dep-mig'
            env1 = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep1)}
            with patch.dict(os.environ, {'PATH': env1['PATH']}, clear=False):
                # 1a. Missing external_mega2_migrator_url refuses EXTERNAL_PG_MISSING_MEGA2_MIGRATOR_URL on --dry-run (0 psql, 0 docker).
                for entry in ('app', 'sm'):
                    psql_log.write_text('', encoding='utf-8')
                    docker_log.write_text('', encoding='utf-8')
                    if entry == 'app':
                        out, err = io.StringIO(), io.StringIO()
                        rc = app.cli_main(
                            [
                                '--non-interactive', '--mode', 'storage-only', '--dry-run',
                                '--set', 'deployment.project_name=migdry',
                                '--set', 'database.mode=external',
                                '--set', f'compose.file={tmp / "migrator.json"}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                            ],
                            environ=env1, stdout=out, stderr=err,
                        )
                        self.assertEqual(rc, 2)
                        self.assertEqual(json.loads(err.getvalue())['error']['code'], 'EXTERNAL_PG_MISSING_MEGA2_MIGRATOR_URL')
                    else:
                        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_MISSING_MEGA2_MIGRATOR_URL$'):
                            sm.cli([
                                '--non-interactive', '-p', 'migdry', '--deploy-dir', str(dep1),
                                '--mode', 'storage-only', '--dry-run',
                                '--set', 'database.mode=external',
                                '--set', f'compose.file={tmp / "migrator.json"}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                            ])
                    self.assertEqual(psql_log.read_text(encoding='utf-8'), '')
                    self.assertEqual(docker_log.read_text(encoding='utf-8'), '')
                    self.assertFalse((dep1 / 'secrets' / 'migdry' / 'mega2-migrator.env').exists())

                # 1b. Failing engine DSN refuses PROBE_FAILED on --dry-run (0 docker, 0 writes).
                (tmp / 'fail-engine').write_text('1', encoding='utf-8')
                for entry in ('app', 'sm'):
                    docker_log.write_text('', encoding='utf-8')
                    if entry == 'app':
                        out, err = io.StringIO(), io.StringIO()
                        rc = app.cli_main(
                            [
                                '--non-interactive', '--mode', 'storage-only', '--dry-run',
                                '--set', 'deployment.project_name=migdry',
                                '--set', 'database.mode=external',
                                '--set', f'compose.file={tmp / "migrator.json"}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                                '--secret-file', f'database.external_mega2_migrator_url={mig_f}',
                            ],
                            environ=env1, stdout=out, stderr=err,
                        )
                        self.assertEqual(rc, 2)
                        self.assertEqual(json.loads(err.getvalue())['error']['code'], 'PROBE_FAILED')
                    else:
                        with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                            sm.cli([
                                '--non-interactive', '-p', 'migdry', '--deploy-dir', str(dep1),
                                '--mode', 'storage-only', '--dry-run',
                                '--set', 'database.mode=external',
                                '--set', f'compose.file={tmp / "migrator.json"}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                                '--secret-file', f'database.external_mega2_migrator_url={mig_f}',
                            ])
                    self.assertEqual(docker_log.read_text(encoding='utf-8'), '')
                    self.assertFalse((dep1 / 'secrets' / 'migdry' / 'mega2-migrator.env').exists())
                (tmp / 'fail-engine').unlink()

                # 1c. Valid migrator DSN succeeds on --dry-run, probes ['control', 'app', 'engine'] once each, 0 docker calls, 0 writes.
                for entry in ('app', 'sm'):
                    psql_log.write_text('', encoding='utf-8')
                    docker_log.write_text('', encoding='utf-8')
                    if entry == 'app':
                        out, err = io.StringIO(), io.StringIO()
                        rc = app.cli_main(
                            [
                                '--non-interactive', '--mode', 'storage-only', '--dry-run',
                                '--set', 'deployment.project_name=migdry',
                                '--set', 'database.mode=external',
                                '--set', f'compose.file={tmp / "migrator.json"}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                                '--secret-file', f'database.external_mega2_migrator_url={mig_f}',
                            ],
                            environ=env1, stdout=out, stderr=err,
                        )
                        self.assertEqual(rc, 0, err.getvalue())
                    else:
                        with patch('sys.stdout', new_callable=io.StringIO):
                            sm.cli([
                                '--non-interactive', '-p', 'migdry', '--deploy-dir', str(dep1),
                                '--mode', 'storage-only', '--dry-run',
                                '--set', 'database.mode=external',
                                '--set', f'compose.file={tmp / "migrator.json"}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                                '--secret-file', f'database.external_mega2_migrator_url={mig_f}',
                            ])
                    self.assertEqual(_probe_log_lines(psql_log, 'user'), ['control', 'app', 'engine'])
                    self.assertEqual([ln for ln in docker_log.read_text(encoding='utf-8').splitlines() if not ln.startswith('volume ls ')], [])
                    self.assertFalse((dep1 / 'secrets' / 'migdry').exists())

                # 1d. Inactive migrator (storage.json without mega2-migrator) succeeds on --dry-run without engine DSN & 0 docker calls.
                psql_log.write_text('', encoding='utf-8')
                docker_log.write_text('', encoding='utf-8')
                out_in, err_in = io.StringIO(), io.StringIO()
                rc_in = app.cli_main(
                    [
                        '--non-interactive', '--mode', 'storage-only', '--dry-run',
                        '--set', 'deployment.project_name=migdry',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "storage.json"}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ],
                    environ=env1, stdout=out_in, stderr=err_in,
                )
                self.assertEqual(rc_in, 0, err_in.getvalue())
                self.assertEqual(_probe_log_lines(psql_log, 'user'), ['control', 'app'])
                self.assertEqual([ln for ln in docker_log.read_text(encoding='utf-8').splitlines() if not ln.startswith('volume ls ')], [])

                # 1e. Live install probes each enabled identity ONCE (no double engine probe).
                psql_log.write_text('', encoding='utf-8')
                out_lv, err_lv = io.StringIO(), io.StringIO()
                rc_lv = app.cli_main(
                    [
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=migdry',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "migrator.json"}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                        '--secret-file', f'database.external_mega2_migrator_url={mig_f}',
                    ],
                    environ=env1, stdout=out_lv, stderr=err_lv,
                )
                self.assertEqual(rc_lv, 0, err_lv.getvalue())
                self.assertEqual(_probe_log_lines(psql_log, 'user'), ['control', 'app', 'engine'])

                # 2. Claude R20 P2-1: Real install refuses EXTERNAL_PG_STATE_CONFLICT with 0 psql calls when postgres.env or WAL exists.
                (tmp / 'fail-all-psql').write_text('1', encoding='utf-8')
                for artifact, body in (('postgres.env', 'POSTGRES_PASSWORD=localpw\n'), (sm.WAL, '{}')):
                    conflict_dep = tmp / f'dep-conflict-{artifact}'
                    conflict_sec = conflict_dep / 'secrets' / 'confproj'
                    conflict_sec.mkdir(parents=True, mode=0o700)
                    sm.atomic_write(conflict_sec / artifact, body)
                    psql_log.write_text('', encoding='utf-8')
                    c_env = {**env1, 'MEGA2_DEPLOY_DIR': str(conflict_dep)}
                    out_cf, err_cf = io.StringIO(), io.StringIO()
                    rc_cf = app.cli_main(
                        [
                            '--non-interactive', '--mode', 'storage-only',
                            '--set', 'deployment.project_name=confproj',
                            '--set', 'database.mode=external',
                            '--set', f'compose.file={tmp / "storage.json"}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ],
                        environ=c_env, stdout=out_cf, stderr=err_cf,
                    )
                    self.assertEqual(rc_cf, 2)
                    self.assertEqual(json.loads(err_cf.getvalue())['error']['code'], 'EXTERNAL_PG_STATE_CONFLICT')
                    self.assertEqual(psql_log.read_text(encoding='utf-8'), '')
                (tmp / 'fail-all-psql').unlink()

                # 3. Claude R20 P2-2: symlinked secrets/<project> external --dry-run refuses UNSAFE_PATH with 0 psql calls (kills Y10).
                sym_dep = tmp / 'dep-symlink'
                (sym_dep / 'secrets').mkdir(parents=True, mode=0o700)
                sym_target = tmp / 'sym-target'
                sym_target.mkdir()
                os.symlink(str(sym_target), sym_dep / 'secrets' / 'symproj')
                s_env = {**env1, 'MEGA2_DEPLOY_DIR': str(sym_dep)}
                for entry in ('app', 'sm'):
                    psql_log.write_text('', encoding='utf-8')
                    if entry == 'app':
                        out_sy, err_sy = io.StringIO(), io.StringIO()
                        rc_sy = app.cli_main(
                            [
                                '--non-interactive', '--mode', 'storage-only', '--dry-run',
                                '--set', 'deployment.project_name=symproj',
                                '--set', 'database.mode=external',
                                '--set', f'compose.file={tmp / "storage.json"}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                            ],
                            environ=s_env, stdout=out_sy, stderr=err_sy,
                        )
                        self.assertEqual(rc_sy, 2)
                        self.assertEqual(json.loads(err_sy.getvalue())['error']['code'], 'UNSAFE_PATH')
                    else:
                        with self.assertRaisesRegex(sm.Refusal, '^UNSAFE_PATH$'):
                            sm.cli([
                                '--non-interactive', '-p', 'symproj', '--deploy-dir', str(sym_dep),
                                '--mode', 'storage-only', '--dry-run',
                                '--set', 'database.mode=external',
                                '--set', f'compose.file={tmp / "storage.json"}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                            ])
                    self.assertEqual(psql_log.read_text(encoding='utf-8'), '')

                # 4. Codex R21 P2-2 + Claude R21 P2-1/P2-2:
                #    - --dry-run and --print-config --dry-run with access.scope=external refuse UNSUPPORTED_EXTERNAL_OVERRIDE with 0 psql calls.
                #    - Block YAML, quoted YAML, include:, flow-style YAML, explicit-fallback YAML, and --print-config migrator gates (Z3-Z6, Z10-Z11).
                #    - rotate(..., dry_run=True) with an interrupted install marker does not fail (Z12).
                scope_dep = tmp / 'dep-scope-dry'
                scope_env = {**env1, 'MEGA2_DEPLOY_DIR': str(scope_dep)}
                for sc_args in (['--dry-run'], ['--print-config', '--dry-run']):
                    for entry in ('app', 'sm'):
                        psql_log.write_text('', encoding='utf-8')
                        if entry == 'app':
                            out_sc, err_sc = io.StringIO(), io.StringIO()
                            rc_sc = app.cli_main(
                                [
                                    '--non-interactive', '--mode', 'storage-only', *sc_args,
                                    '--set', 'deployment.project_name=scproj',
                                    '--set', 'database.mode=external',
                                    '--set', 'access.scope=external',
                                    '--set', 'access.domain=mega.example.test',
                                    '--set', f'compose.file={tmp / "storage.json"}',
                                    '--secret-file', f'database.external_mega2_url={app_f}',
                                    '--secret-file', f'database.external_admin_url={adm_f}',
                                ],
                                environ=scope_env, stdout=out_sc, stderr=err_sc,
                            )
                            self.assertEqual(rc_sc, 2)
                            self.assertEqual(json.loads(err_sc.getvalue())['error']['code'], 'UNSUPPORTED_EXTERNAL_OVERRIDE')
                        else:
                            with self.assertRaises(sm.Refusal) as sc_ctx:
                                sm.cli([
                                    '--non-interactive', '-p', 'scproj', '--deploy-dir', str(scope_dep),
                                    '--mode', 'storage-only', *sc_args,
                                    '--set', 'database.mode=external',
                                    '--set', 'access.scope=external',
                                    '--set', 'access.domain=mega.example.test',
                                    '--set', f'compose.file={tmp / "storage.json"}',
                                    '--secret-file', f'database.external_mega2_url={app_f}',
                                    '--secret-file', f'database.external_admin_url={adm_f}',
                                ])
                            self.assertEqual(sc_ctx.exception.code, 'UNSUPPORTED_EXTERNAL_OVERRIDE')
                        self.assertEqual(psql_log.read_text(encoding='utf-8'), '')

                inc_file = tmp / 'inc-mig.yml'
                inc_file.write_text('services:\n  mega2-migrator:\n    image: mega2-migrator:1\n', encoding='utf-8')
                yaml_variants = [
                    ('block_yaml', 'services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n  mega2:\n    image: mega2:1\n  mega2-migrator:\n    image: mega2-migrator:1\n', False),
                    ('quoted_yaml', 'services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n  mega2:\n    image: mega2:1\n  "mega2-migrator":\n    image: mega2-migrator:1\n', False),
                    ('include_yaml', f'include:\n  - {inc_file}\nservices:\n  postgres:\n    image: postgres:18.7-alpine3.24\n  mega2:\n    image: mega2:1\n', True),
                    ('quoted_include_dq', f'"include": [{inc_file}]\nservices:\n  postgres:\n    image: postgres:18.7-alpine3.24\n  mega2:\n    image: mega2:1\n', True),
                    ('quoted_include_sq', f"'include': [{inc_file}]\nservices:\n  postgres:\n    image: postgres:18.7-alpine3.24\n  mega2:\n    image: mega2:1\n", True),
                    ('flow_yaml', 'services: {postgres: {image: postgres:18.7-alpine3.24}, mega2: {image: mega2:1}, mega2-migrator: {image: mega2-migrator:1}}\n', True),
                    ('explicit_unparseable_yaml', 'services:\n  postgres:\n    image: postgres:18.7-alpine3.24\n  engine:\n    env_file: [a.env]\n', True),
                ]
                def fallback_docker_quiet(cmd, payload='', env=None):
                    if cmd[:2] == ['docker', 'compose'] and '--format' in cmd:
                        return json.dumps(migrator_model)
                    raise AssertionError(cmd)
                for yname, ytext, needs_docker in yaml_variants:
                    ypath = tmp / f'{yname}.yml'
                    ypath.write_text(ytext, encoding='utf-8')
                    with self.subTest(yaml_variant=yname):
                        for check_flag in ('--dry-run', '--print-config'):
                            cm_q = patch.object(sm, 'quiet', side_effect=fallback_docker_quiet) if needs_docker else patch.object(sm, 'quiet', side_effect=AssertionError('0 docker calls'))
                            with cm_q:
                                out_y, err_y = io.StringIO(), io.StringIO()
                                rc_y = app.cli_main(
                                    [
                                        '--non-interactive', '--mode', 'storage-only', check_flag,
                                        '--set', 'deployment.project_name=migyaml',
                                        '--set', 'database.mode=external',
                                        '--set', f'compose.file={ypath}',
                                        '--secret-file', f'database.external_mega2_url={app_f}',
                                        '--secret-file', f'database.external_admin_url={adm_f}',
                                    ],
                                    environ=env1, stdout=out_y, stderr=err_y,
                                )
                                self.assertEqual(rc_y, 2)
                                self.assertEqual(json.loads(err_y.getvalue())['error']['code'], 'EXTERNAL_PG_MISSING_MEGA2_MIGRATOR_URL')
                                with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_MISSING_MEGA2_MIGRATOR_URL$'):
                                    sm.cli([
                                        '--non-interactive', '-p', 'migyaml', '--deploy-dir', str(dep1),
                                        '--mode', 'storage-only', check_flag,
                                        '--set', 'database.mode=external',
                                        '--set', f'compose.file={ypath}',
                                        '--secret-file', f'database.external_mega2_url={app_f}',
                                        '--secret-file', f'database.external_admin_url={adm_f}',
                                    ])

                # Z5 guard: non-explicit default compose filename failing parse returns False (0 docker calls).
                bad_def_dir = tmp / 'bad-default-cwd'
                bad_def_dir.mkdir()
                (bad_def_dir / 'macos-orbstack-storage-only-compose.yml').write_text('services:\n  mega2:\n    env_file: [bad.env]\n', encoding='utf-8')
                prev_cwd = os.getcwd()
                try:
                    os.chdir(bad_def_dir)
                    with patch.object(sm, 'quiet', side_effect=AssertionError('implicit parse error must not call docker')):
                        self.assertFalse(sm._compose_has_mega2_migrator({
                            'deployment.platform': 'macos',
                            'deployment.mode': 'storage-only',
                            'deployment.deploy_dir': str(bad_def_dir),
                            'deployment.project_name': 'migyaml',
                        }))
                    # Codex R29 P1: require_source=True on implicit bad compose filename falls back to docker compose config (PROBE_FAILED / missing services),
                    # and implicit YAML with short-form named volume + top-level volumes.<k>.name preserves volume names on --dry-run (both sm.cli and app.cli_main).
                    with patch.object(sm, 'quiet', side_effect=sm.Refusal('PROBE_FAILED', 'bad compose')):
                        with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED:'):
                            sm._inspect_external_compose_model({
                                'deployment.platform': 'macos',
                                'deployment.mode': 'storage-only',
                                'deployment.deploy_dir': str(bad_def_dir),
                                'deployment.project_name': 'migyaml',
                            }, include_yaml_volumes=True, require_source=True)
                    app_imp = write_secret(tmp / 'imp-app.dsn', cfg['database.external_mega2_url'])
                    adm_imp = write_secret(tmp / 'imp-adm.dsn', cfg['database.external_admin_url'])
                    (bad_def_dir / 'macos-orbstack-storage-only-compose.yml').write_text(
                        'services:\n  postgres:\n    image: p\n  redis:\n    image: r\n  rustfs:\n    image: rf\n  rustfs-init:\n    image: ri\n'
                        '  mega2:\n    image: m2\n    volumes:\n      - archive_data:/var/lib/mega2\n'
                        'volumes:\n  archive_data:\n    name: ext_imp_named_vol\n  mega2-postgres: {}\n  mega2-data: {}\n  mega2-rustfs: {}\n',
                        encoding='utf-8',
                    )
                    imp_merged = json.loads(json.dumps(storage_model))
                    imp_merged['services']['mega2']['volumes'] = [{'type': 'volume', 'source': 'archive_data', 'target': '/var/lib/mega2'}]
                    imp_merged['volumes']['archive_data'] = {'name': 'ext_imp_named_vol'}
                    imp_named_cat = _Dl27Catalog(include_engine_on_megaui=False)
                    def imp_named_quiet(cmd, payload='', env=None):
                        if cmd[0] == 'psql':
                            return _quiet_psql_catalog(imp_named_cat, payload, env)
                        if cmd[:2] == ['docker', 'compose'] and '--format' in cmd:
                            return json.dumps(imp_merged)
                        if cmd[:3] == ['docker', 'volume', 'ls']:
                            return '' if any('label=' in str(tok) for tok in cmd) else 'ext_imp_named_vol\n'
                        raise AssertionError(cmd)
                    with patch.object(sm, 'quiet', side_effect=imp_named_quiet):
                        with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                            sm.cli([
                                '--non-interactive', '-p', 'impnamed', '--deploy-dir', str(bad_def_dir),
                                '--mode', 'storage-only', '--dry-run',
                                '--set', 'deployment.platform=macos',
                                '--set', 'database.mode=external',
                                '--secret-file', f'database.external_mega2_url={app_imp}',
                                '--secret-file', f'database.external_admin_url={adm_imp}',
                            ])
                        out_in, err_in = io.StringIO(), io.StringIO()
                        rc_in = app.cli_main([
                            '--non-interactive', '--mode', 'storage-only', '--dry-run',
                            '--set', 'deployment.project_name=impnamed',
                            '--set', 'deployment.platform=macos',
                            '--set', 'database.mode=external',
                            '--secret-file', f'database.external_mega2_url={app_imp}',
                            '--secret-file', f'database.external_admin_url={adm_imp}',
                        ], environ={**env1, 'MEGA2_DEPLOY_DIR': str(bad_def_dir)}, stdout=out_in, stderr=err_in)
                        self.assertEqual(rc_in, 2)
                        self.assertEqual(json.loads(err_in.getvalue())['error']['code'], 'UNMANAGED_VOLUME')

                    # Implicit unparseable file also fails closed on both CLIs when require_source=True dry-run invokes docker compose config.
                    (bad_def_dir / 'macos-orbstack-storage-only-compose.yml').write_text('services:\n  mega2:\n    env_file: [bad.env]\n', encoding='utf-8')
                    imp_bad_cat = _Dl27Catalog(include_engine_on_megaui=False)
                    def imp_bad_quiet(cmd, payload='', env=None):
                        if cmd[0] == 'psql':
                            return _quiet_psql_catalog(imp_bad_cat, payload, env)
                        if cmd[:2] == ['docker', 'compose'] and '--format' in cmd:
                            return json.dumps({'services': {'mega2': {}}, 'volumes': dict(storage_model['volumes'])})
                        if cmd[:3] == ['docker', 'volume', 'ls']:
                            return ''
                        raise AssertionError(cmd)
                    with patch.object(sm, 'quiet', side_effect=imp_bad_quiet):
                        with self.assertRaisesRegex(sm.Refusal, '^INVALID_COMPOSE_MODEL$'):
                            sm.cli([
                                '--non-interactive', '-p', 'impbad', '--deploy-dir', str(bad_def_dir),
                                '--mode', 'storage-only', '--dry-run',
                                '--set', 'deployment.platform=macos',
                                '--set', 'database.mode=external',
                                '--secret-file', f'database.external_mega2_url={app_imp}',
                                '--secret-file', f'database.external_admin_url={adm_imp}',
                            ])
                        out_ib, err_ib = io.StringIO(), io.StringIO()
                        rc_ib = app.cli_main([
                            '--non-interactive', '--mode', 'storage-only', '--dry-run',
                            '--set', 'deployment.project_name=impbad',
                            '--set', 'deployment.platform=macos',
                            '--set', 'database.mode=external',
                            '--secret-file', f'database.external_mega2_url={app_imp}',
                            '--secret-file', f'database.external_admin_url={adm_imp}',
                        ], environ={**env1, 'MEGA2_DEPLOY_DIR': str(bad_def_dir)}, stdout=out_ib, stderr=err_ib)
                        self.assertEqual(rc_ib, 2)
                        self.assertEqual(json.loads(err_ib.getvalue())['error']['code'], 'INVALID_COMPOSE_MODEL')
                finally:
                    os.chdir(prev_cwd)

                # Z12: rotate(..., dry_run=True) with an interrupted install marker does NOT fail or unlink marker.
                dry_rot_root = tmp / 'dry-rot-interrupted'
                dry_rot_root.mkdir(parents=True, mode=0o700)
                sm.ensure_project_secrets(dry_rot_root, mode='storage-only', explicit_secrets={sm.PG: 'old'})
                sm.atomic_write(dry_rot_root / sm.FIRST_PUBLISH_TX, '{"mode": "storage-only"}\n')
                class _DummyBackend:
                    def login(self, r, p): raise AssertionError('dry_run must not login')
                    def alter(self, s, p): raise AssertionError('dry_run must not alter')
                sm.rotate(dry_rot_root, 'mega2', _DummyBackend(), regenerate=True, dry_run=True, mode='storage-only')
                self.assertTrue((dry_rot_root / sm.FIRST_PUBLISH_TX).exists())

    def test_dl27_pre_journal_snapshot_failure_and_second_crash_preserve_complete_generation(self):
        storage_model = {
            'services': {
                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                'redis': {'image': 'redis:8'},
                'rustfs': {'image': 'rustfs:1'},
                'rustfs-init': {'image': 'rustfs:1'},
                **upgrade_jobs(),
                'mega2': {
                    'image': 'mega2:1',
                    'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@postgres:5432/mega2'},
                },
            },
            'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
        }
        megaui_model = {
            'services': {
                **storage_model['services'],
                'website-db-init': {'image': 'dbinit:1'},
                'megaui-collab': {'image': 'collab:1'},
                'megaui-next': {'image': 'web:1'},
            },
            'volumes': dict(storage_model['volumes']),
        }
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            (tmp / 'megaui.json').write_text(json.dumps(megaui_model), encoding='utf-8')
            pw_state = {'pw': 'p%@$'}

            def psql_stub(command, payload='', env=None):
                dsn = command[-1]
                pw = env['PGPASSWORD']
                dsn_user = env.get('PGUSER') or ('control' if 'control@' in dsn else 'app')
                if payload.strip().startswith('ALTER ROLE "app" PASSWORD '):
                    sec_r = tmp / 'deploy' / 'secrets' / 'presnap'
                    pw_state['pw'] = json.loads((sec_r / sm.WAL).read_text())['pending_new_secret']
                    return ''
                if pw.startswith('invalid-') or (dsn_user == 'app' and pw != pw_state['pw']) or (dsn_user == 'control' and pw != 'p%@$'):
                    raise sm.Refusal('AUTH_REJECTED')
                if 'rolsuper' in payload:
                    return '[{"is_super":true,"is_bypass":true}]'
                if 'current_user' in payload:
                    return dsn_user + '\n'
                db = dsn.rsplit('/', 1)[-1].split('?', 1)[0]
                return json.dumps([{'current_database': db}]) + '\n'

            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            web_f = write_secret(tmp / 'web.dsn', cfg['database.external_megaui_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            write_psql_stub(bindir / 'psql')

            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                out_i, err_i = io.StringIO(), io.StringIO()
                self.assertEqual(app.cli_main([
                    '--non-interactive', '--mode', 'storage-only',
                    '--set', 'deployment.project_name=presnap',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={tmp / "storage.json"}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], environ=env, stdout=out_i, stderr=err_i), 0, err_i.getvalue())
            sec_root = deploy_dir / 'secrets' / 'presnap'
            before_bytes = _credential_snapshot(sec_root)

            upgrade_args = [
                '--non-interactive', '--mode', 'megaui',
                '--set', 'deployment.project_name=presnap',
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=true',
                '--set', f'compose.file={tmp / "megaui.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
                '--secret-file', f'database.external_megaui_url={web_f}',
            ]
            real_write_raw = sm._write_atomic_raw
            snap_hit = {'done': False}

            def fail_once_snap(path, text):
                if Path(path) == sec_root / sm.PUBLISH_COMPOSE_SNAP and not snap_hit['done']:
                    snap_hit['done'] = True
                    raise OSError(28, 'No space left on device')
                return real_write_raw(path, text)

            out_f, err_f = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False), \
                    patch.object(sm, '_write_atomic_raw', side_effect=fail_once_snap):
                rc_f = app.cli_main(upgrade_args, environ=env, stdout=out_f, stderr=err_f)
            self.assertEqual(rc_f, 2)
            self.assertTrue(snap_hit['done'])
            self.assertEqual(json.loads(err_f.getvalue())['error']['code'], 'OPERATION_FAILED')
            self.assertEqual(_credential_snapshot(sec_root), before_bytes)
            self.assertTrue(sm._read_generation(sec_root).get('complete'))
            self.assertFalse((sec_root / sm.PUBLISH_TX).exists())

            # Second interruption right after writing PUBLISH_COMPOSE_SNAP (before PUBLISH_TX) keeps generation complete,
            # and both reinstall retry and credential rotation succeed cleanly after cleanup.
            crash_runner = (
                'import os, pathlib, sys\n'
                'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                'from deploy_local.py import secrets_mgr as sm\n'
                'orig_write = sm._write_atomic_raw\n'
                'target_snap = pathlib.Path(sys.argv[2])\n'
                'def exit_after_snap(path, text):\n'
                '    orig_write(path, text)\n'
                '    if pathlib.Path(path) == target_snap:\n'
                '        os._exit(98)\n'
                'sm._write_atomic_raw = exit_after_snap\n'
                'sm.cli(sys.argv[3:])\n'
            )
            sm_upgrade_args = [
                '--non-interactive', '-p', 'presnap', '--deploy-dir', str(deploy_dir),
                '--mode', 'megaui', '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=true',
                '--set', f'compose.file={tmp / "megaui.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
                '--secret-file', f'database.external_megaui_url={web_f}',
            ]
            crashed = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_runner, str(STAGE), str(sec_root / sm.PUBLISH_COMPOSE_SNAP), *sm_upgrade_args],
                cwd=str(STAGE), env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(crashed.returncode, 98, crashed.stderr)
            self.assertTrue((sec_root / sm.PUBLISH_COMPOSE_SNAP).exists())
            self.assertFalse((sec_root / sm.PUBLISH_TX).exists())
            self.assertTrue(sm._read_generation(sec_root).get('complete'))

            # Credential rotation over leftover uncommitted snapshot artifact reconciles and succeeds.
            with patch.dict(os.environ, env, clear=False), \
                    patch.object(sm, 'inspect_volumes', return_value=False), \
                    patch.object(sm, 'quiet', side_effect=psql_stub):
                sm.cli([
                    '--non-interactive', '-p', 'presnap', '--deploy-dir', str(deploy_dir),
                    '--mode', 'storage-only', '--set', 'database.mode=external',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--regenerate-secrets',
                ])
            self.assertFalse((sec_root / sm.PUBLISH_COMPOSE_SNAP).exists())
            self.assertFalse((sec_root / sm.WAL).exists())
            self.assertEqual(sm.read_env(sec_root / 'mega2.env')['MEGA_DATABASE__DB_URL'].split(':', 2)[2].split('@', 1)[0], pw_state['pw'])

            # Synchronize caller's business DSN with rotated password and retry the megaui upgrade cleanly.
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'].replace('p%25%40%24', pw_state['pw']))
            upgrade_args = [
                '--non-interactive', '--mode', 'megaui',
                '--set', 'deployment.project_name=presnap',
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=true',
                '--set', f'compose.file={tmp / "megaui.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
                '--secret-file', f'database.external_megaui_url={web_f}',
            ]
            out_ok, err_ok = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                self.assertEqual(app.cli_main(upgrade_args, environ=env, stdout=out_ok, stderr=err_ok), 0, err_ok.getvalue())
            self.assertTrue((sec_root / 'megaui-next.env').is_file())
            self.assertTrue(sm._read_generation(sec_root).get('complete'))

    def test_dl27_json_include_migrator_and_storage_reinstall_reconciles_excluded_containers(self):
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            inc_mig = tmp / 'inc-mig.yml'
            inc_mig.write_text('services:\n  mega2-migrator:\n    image: mega2-migrator:1\n', encoding='utf-8')
            base_storage = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            json_with_include = dict(base_storage, include=[str(inc_mig)])
            merged_with_mig = {
                'services': dict(base_storage['services'], **{'mega2-migrator': {'image': 'mega2-migrator:1'}}),
                'volumes': dict(base_storage['volumes']),
            }
            (tmp / 'storage-inc.json').write_text(json.dumps(json_with_include), encoding='utf-8')
            (tmp / 'storage.json').write_text(json.dumps(base_storage), encoding='utf-8')
            megaui_model = {
                'services': dict(base_storage['services'], **{
                    'website-db-init': {'image': 'dbinit:1'},
                    'megaui-collab': {'image': 'collab:1'},
                    'megaui-next': {'image': 'web:1'},
                }),
                'volumes': dict(base_storage['volumes']),
            }
            (tmp / 'megaui.json').write_text(json.dumps(megaui_model), encoding='utf-8')

            docker_log = tmp / 'docker.log'
            running_excluded = tmp / 'running-excluded'
            fail_ps = tmp / 'fail-ps'
            write_psql_stub(bindir / 'psql')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then\n'
                f'  if [ -f "{fail_ps}" ]; then exit 1; fi\n'
                f'  if [ -f "{running_excluded}" ]; then\n'
                '    case "$*" in\n'
                '      *com.docker.compose.project=retirelive*com.docker.compose.service=megaui-next*) printf "cid-web-1\\n" ;;\n'
                '      *com.docker.compose.project=retirelive*com.docker.compose.service=megaui-collab*) printf "cid-collab-2\\n" ;;\n'
                '    esac\n'
                '  fi\n'
                '  exit 0\n'
                'fi\n'
                'if [ "$1" = "rm" ] && [ "$2" = "-f" ]; then\n'
                f'  rm -f "{running_excluded}"\n'
                '  exit 0\n'
                'fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then\n'
                f'      if [ "$farg" = "{tmp / "storage-inc.json"}" ]; then\n'
                '        cat "' + str(tmp / 'merged-inc.json') + '"\n'
                '      else\n'
                '        cat "$farg"\n'
                '      fi\n'
                '      exit 0\n'
                '    fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            (tmp / 'merged-inc.json').write_text(json.dumps(merged_with_mig), encoding='utf-8')

            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            web_f = write_secret(tmp / 'web.dsn', cfg['database.external_megaui_url'])
            mig_f = write_secret(tmp / 'mig.dsn', cfg['database.external_mega2_migrator_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }

            # Codex R22 P2-1: JSON include pulling in mega2-migrator fails closed on --print-config, --dry-run, and install
            # across BOTH app.cli_main and secrets_mgr.cli when external_mega2_migrator_url is omitted, and passes when supplied.
            with patch.dict(os.environ, env, clear=False):
                for check_flag in ('--print-config', '--dry-run', None):
                    base_inc = [
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=jsoninc',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "storage-inc.json"}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ]
                    if check_flag:
                        base_inc.append(check_flag)
                    out_m, err_m = io.StringIO(), io.StringIO()
                    rc_m = app.cli_main(base_inc, environ=env, stdout=out_m, stderr=err_m)
                    self.assertEqual(rc_m, 2)
                    self.assertEqual(json.loads(err_m.getvalue())['error']['code'], 'EXTERNAL_PG_MISSING_MEGA2_MIGRATOR_URL')
                    with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_MISSING_MEGA2_MIGRATOR_URL$'):
                        sm.cli([
                            '--non-interactive', '-p', 'jsoninc', '--deploy-dir', str(deploy_dir),
                            '--mode', 'storage-only',
                            *([] if not check_flag else [check_flag]),
                            '--set', 'database.mode=external',
                            '--set', f'compose.file={tmp / "storage-inc.json"}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ])

                # With migrator DSN supplied, --print-config, --dry-run, and install all succeed and publish mega2-migrator.env.
                for check_flag in ('--print-config', '--dry-run'):
                    out_ok, err_ok = io.StringIO(), io.StringIO()
                    rc_ok = app.cli_main([
                        '--non-interactive', '--mode', 'storage-only', check_flag,
                        '--set', 'deployment.project_name=jsoninc',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "storage-inc.json"}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                        '--secret-file', f'database.external_mega2_migrator_url={mig_f}',
                    ], environ=env, stdout=out_ok, stderr=err_ok)
                    self.assertEqual(rc_ok, 0, err_ok.getvalue())
                sm.cli([
                    '--non-interactive', '-p', 'jsoninc', '--deploy-dir', str(deploy_dir),
                    '--mode', 'storage-only', '--set', 'database.mode=external',
                    '--set', f'compose.file={tmp / "storage-inc.json"}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--secret-file', f'database.external_mega2_migrator_url={mig_f}',
                ])
                self.assertTrue((deploy_dir / 'secrets' / 'jsoninc' / 'mega2-migrator.env').is_file())

                # Codex R22 P2-2: storage-only reinstall removes confirmed project-owned excluded web containers.
                sm.cli([
                    '--non-interactive', '-p', 'retirelive', '--deploy-dir', str(deploy_dir),
                    '--mode', 'megaui', '--set', 'database.mode=external',
                    '--set', 'database.external_prebuilt=true',
                    '--set', f'compose.file={tmp / "megaui.json"}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--secret-file', f'database.external_megaui_url={web_f}',
                ])
                retire_root = deploy_dir / 'secrets' / 'retirelive'
                before_retire_gen = (retire_root / sm.GENERATION_FILE).read_bytes()
                running_excluded.write_text('up\n', encoding='utf-8')
                fail_ps.write_text('1\n', encoding='utf-8')
                with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                    sm.cli([
                        '--non-interactive', '-p', 'retirelive', '--deploy-dir', str(deploy_dir),
                        '--mode', 'storage-only', '--set', 'database.mode=external',
                        '--set', f'compose.file={tmp / "storage.json"}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])
                self.assertEqual((retire_root / sm.GENERATION_FILE).read_bytes(), before_retire_gen)
                fail_ps.unlink()

                docker_log.write_text('', encoding='utf-8')
                sm.cli([
                    '--non-interactive', '-p', 'retirelive', '--deploy-dir', str(deploy_dir),
                    '--mode', 'storage-only', '--set', 'database.mode=external',
                    '--set', f'compose.file={tmp / "storage.json"}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ])
                self.assertFalse(running_excluded.exists())
                self.assertFalse((retire_root / 'megaui-next.env').exists())
                self.assertFalse((retire_root / 'megaui-collab.env').exists())
                docker_calls = docker_log.read_text(encoding='utf-8').splitlines()
                rm_calls = [ln for ln in docker_calls if ln.startswith('rm -f ')]
                self.assertEqual(rm_calls, ['rm -f cid-collab-2 cid-web-1'])

    def test_dl27_non_provisioning_loaders_allow_saved_external_without_secrets(self):
        # Claude R22 P2-1: non-provisioning loaders pass require_external_secrets=False cleanly.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            deploy_dir = tmp / 'deploy'
            deploy_dir.mkdir(mode=0o700)
            state_path = deploy_dir / 'deploy-state.json'
            saved = options_schema.load_state(
                environ={},
                cli_values={
                    'deployment.project_name': 'extsaved',
                    'deployment.deploy_dir': str(deploy_dir),
                    'database.mode': 'external',
                    'database.external_mega2_url': 'postgresql://app:pw@db.example/mega2?sslmode=require',
                    'database.external_admin_url': 'postgresql://adm:pw@db.example/postgres?sslmode=require',
                },
            )
            config_loader.save_explicit_state(saved, state_path, environ={})
            env = {
                'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }
            shown = json.loads(app.show_bytes(environ=env, cli_values={'database.mode': 'external'}).decode('utf-8'))
            self.assertEqual(shown['values']['database.mode'], 'external')

            # Codex R29 P2-1 + Claude R29 P2-1: public `config show` succeeds with redacted JSON without external_admin_url,
            # while `--print-config` and `--dry-run` still fail closed with EXTERNAL_PG_MISSING_ADMIN_URL.
            out_cs, err_cs = io.StringIO(), io.StringIO()
            rc_cs = app.cli_main(['config', 'show'], environ=env, stdout=out_cs, stderr=err_cs)
            self.assertEqual(rc_cs, 0, err_cs.getvalue())
            cs_doc = json.loads(out_cs.getvalue())
            self.assertEqual(cs_doc['values']['database.mode'], 'external')
            self.assertEqual(cs_doc['values']['database.external_admin_url'], '<redacted>')
            for req_args in (['--non-interactive', '--print-config'], ['--non-interactive', '--dry-run']):
                out_req, err_req = io.StringIO(), io.StringIO()
                rc_req = app.cli_main(req_args, environ=env, stdout=out_req, stderr=err_req)
                self.assertEqual(rc_req, 2, req_args)
                self.assertEqual(json.loads(err_req.getvalue())['error']['code'], 'EXTERNAL_PG_MISSING_ADMIN_URL')

            senv = compose_gen.state_from_env(env)
            self.assertEqual(senv['values']['database.mode'], 'external')
            unset_st = compose_gen.state_from_env(
                env,
                state_json=str(state_path),
                cli_ops=[('unset', 'access.domain')],
            )
            self.assertEqual(unset_st['values']['database.mode'], 'external')
            config_loader.apply_secret_inputs(unset_st, environ=env)

            ran_cmds = []
            config_loader.wipe_managed(
                existing_volumes=True,
                confirm_wipe=True,
                environ=env,
                runner=lambda cmd, **_kw: ran_cmds.append(cmd),
            )
            self.assertEqual(ran_cmds, [['docker', 'compose', '-p', 'extsaved', 'down', '-v']])

            # Wizard entry point sourcing real deploy-local.sh with saved external deploy-state.json hits DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED.
            wiz_gw = deploy_dir / 'secrets' / 'extsaved'
            wiz_gw.mkdir(parents=True, mode=0o700)
            wiz_probe = (
                'set -euo pipefail\n'
                f'export HOME="{tmp}" TMPDIR="{tmp}" MEGA2_DEPLOY_LANG="en" MEGA2_DEPLOY_DIR="{deploy_dir}"\n'
                f'{WIZARD_BOOTSTRAP}\n'
                f'TMP_DIR="{tmp}"; TUI_LOG="{tmp}/tui.log"\n'
                f'STATE_DIR="{deploy_dir}"; DEPLOY_DIR="{deploy_dir}"\n'
                f'GATEWAY_DIR="{wiz_gw}"; AUTHORITY_ROOT="{wiz_gw}"\n'
                'PROJECT="extsaved"; PLATFORM="linux"; MODE="storage"; ACCESS="local"; VOLUME_ACTION="create"\n'
                'dl06_validate_scope_evidence() { :; }\n'
                'die() { echo "$1" >&2; exit 2; }\n'
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
            )
            res = subprocess.run(['bash', '-c', wiz_probe], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 2)
            self.assertIn('DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED', res.stderr)

    def test_dl27_quoted_include_migrator_probe_dry_run_mode_services_and_rollback_pins(self):
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            inc_mig = tmp / 'inc-mig.yml'
            inc_mig.write_text('services:\n  mega2-migrator:\n    image: mega2-migrator:1\n', encoding='utf-8')
            base_storage = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            merged_with_mig = {
                'services': dict(base_storage['services'], **{'mega2-migrator': {'image': 'mega2-migrator:1'}}),
                'volumes': dict(base_storage['volumes']),
            }
            q_yaml = tmp / 'quoted-include.yml'
            q_yaml.write_text(
                f'"include": [{inc_mig}]\n'
                'services:\n'
                '  redis:\n    image: redis:8\n'
                '  rustfs:\n    image: rustfs:1\n'
                '  rustfs-init:\n    image: rustfs:1\n'
                '  mega2:\n    image: mega2:1\n',
                encoding='utf-8',
            )
            storage_json = tmp / 'storage.json'
            storage_json.write_text(json.dumps(base_storage), encoding='utf-8')
            megaui_model = {
                'services': dict(base_storage['services'], **{
                    'website-db-init': {'image': 'dbinit:1'},
                    'megaui-collab': {'image': 'collab:1'},
                    'megaui-next': {'image': 'web:1'},
                }),
                'volumes': dict(base_storage['volumes']),
            }
            (tmp / 'megaui.json').write_text(json.dumps(megaui_model), encoding='utf-8')
            (tmp / 'merged-inc.json').write_text(json.dumps(merged_with_mig), encoding='utf-8')

            docker_log = tmp / 'docker.log'
            fail_engine = tmp / 'fail-engine'
            write_psql_stub(bindir / 'psql', fail_engine=fail_engine, extra_controls=('engine',))
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then\n'
                '  case "$*" in\n'
                '    *com.docker.compose.project=rmguard*com.docker.compose.service=megaui-next*) printf "cid-next-1\\n" ;;\n'
                '    *com.docker.compose.project=rmguard*com.docker.compose.service=postgres*) printf "cid-pg-keep\\n" ;;\n'
                '  esac\n'
                '  exit 0\n'
                'fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then\n'
                f'      if [ "$farg" = "{q_yaml}" ]; then cat "{tmp / "merged-inc.json"}"; else cat "$farg"; fi\n'
                '      exit 0\n'
                '    fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            web_f = write_secret(tmp / 'web.dsn', cfg['database.external_megaui_url'])
            mig_f = write_secret(tmp / 'mig.dsn', cfg['database.external_mega2_migrator_url'])
            init_f = write_secret(tmp / 'init.dsn', cfg['database.external_db_init_admin_url'])
            migr_f = write_secret(tmp / 'migr.dsn', cfg['database.external_migrator_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}

            with patch.dict(os.environ, env, clear=False):
                # 1. Codex R23 P1: quoted "include": with failing engine DSN fails closed with PROBE_FAILED on --dry-run and install (never publishing or starting up).
                fail_engine.write_text('1\n', encoding='utf-8')
                out_fd, err_fd = io.StringIO(), io.StringIO()
                rc_fd = app.cli_main([
                    '--non-interactive', '--mode', 'storage-only', '--dry-run',
                    '--set', 'deployment.project_name=qfail',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={q_yaml}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--secret-file', f'database.external_mega2_migrator_url={mig_f}',
                ], environ=env, stdout=out_fd, stderr=err_fd)
                self.assertEqual(rc_fd, 2)
                self.assertEqual(json.loads(err_fd.getvalue())['error']['code'], 'PROBE_FAILED')

                # Also exercise install_external_from_state late migrator_probed guard directly when verify_external ran with migrator_probed=False.
                st_mig, _rt_mig = sm.cli_state([
                    '--non-interactive', '-p', 'qfail2', '--deploy-dir', str(dep),
                    '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={q_yaml}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--secret-file', f'database.external_mega2_migrator_url={mig_f}',
                ])
                with patch.object(sm, '_compose_has_mega2_migrator', return_value=False):
                    with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                        sm.install_external_from_state(st_mig)
                self.assertFalse((dep / 'secrets' / 'qfail2' / 'mega2-migrator.env').exists())
                fail_engine.unlink()
                write_psql_stub(bindir / 'psql', fail_engine=fail_engine, include_engine_on_megaui=False)

                # 2. Codex R23 P2-1: storage.json under --mode megaui fails INVALID_COMPOSE_MODEL on --dry-run (app, sm, and retained prepare_external).
                for pb in ('false', 'true'):
                    pb_secs = ['--secret-file', f'database.external_mega2_url={app_f}',
                               '--secret-file', f'database.external_admin_url={adm_f}',
                               '--secret-file', f'database.external_megaui_url={web_f}']
                    if pb == 'false':
                        pb_secs.extend(['--secret-file', f'database.external_db_init_admin_url={init_f}',
                                        '--secret-file', f'database.external_migrator_url={migr_f}'])
                    out_ic, err_ic = io.StringIO(), io.StringIO()
                    rc_ic = app.cli_main([
                        '--non-interactive', '--mode', 'megaui', '--dry-run',
                        '--set', f'deployment.project_name=icm{pb}',
                        '--set', 'database.mode=external',
                        '--set', f'database.external_prebuilt={pb}',
                        '--set', f'compose.file={storage_json}',
                        *pb_secs,
                    ], environ=env, stdout=out_ic, stderr=err_ic)
                    self.assertEqual(rc_ic, 2)
                    self.assertEqual(json.loads(err_ic.getvalue())['error']['code'], 'INVALID_COMPOSE_MODEL')
                    with self.assertRaisesRegex(sm.Refusal, '^INVALID_COMPOSE_MODEL$'):
                        sm.cli([
                            '--non-interactive', '-p', f'icm{pb}', '--deploy-dir', str(dep),
                            '--mode', 'megaui', '--dry-run',
                            '--set', 'database.mode=external',
                            '--set', f'database.external_prebuilt={pb}',
                            '--set', f'compose.file={storage_json}',
                            *pb_secs,
                        ])
                ret_root = dep / 'secrets' / 'icmret'
                ret_root.mkdir(parents=True, mode=0o700)
                with self.assertRaisesRegex(sm.Refusal, '^INVALID_COMPOSE_MODEL$'):
                    sm.prepare_external(
                        ret_root,
                        {
                            'deployment.mode': 'megaui',
                            'deployment.project_name': 'icmret',
                            'deployment.deploy_dir': str(dep),
                            'database.mode': 'external',
                            'database.external_prebuilt': False,
                            'compose.file': str(storage_json),
                            'database.external_mega2_url': cfg['database.external_mega2_url'],
                            'database.external_admin_url': cfg['database.external_admin_url'],
                            'database.external_megaui_url': cfg['database.external_megaui_url'],
                            'database.external_migrator_url': cfg['database.external_migrator_url'],
                            'database.external_db_init_admin_url': cfg['database.external_db_init_admin_url'],
                        },
                        existing=False,
                        dry_run=True,
                    )

                # 3. Claude R23 P2-2:
                # (a) Failure after _excluded_external_container_ids runs 0 `rm -f`, and successful storage-only keeps postgres container untouched.
                sm.cli([
                    '--non-interactive', '-p', 'rmguard', '--deploy-dir', str(dep),
                    '--mode', 'megaui', '--set', 'database.mode=external',
                    '--set', 'database.external_prebuilt=true',
                    '--set', f'compose.file={tmp / "megaui.json"}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--secret-file', f'database.external_megaui_url={web_f}',
                ])
                docker_log.write_text('', encoding='utf-8')
                real_atomic = sm.atomic_write
                def fail_live_cmp(path, text):
                    if Path(path) == dep / 'secrets' / 'rmguard' / 'deploy-local.compose.yml':
                        raise OSError('disk full before commit')
                    return real_atomic(path, text)
                with patch.object(sm, 'atomic_write', side_effect=fail_live_cmp):
                    out_rmf, err_rmf = io.StringIO(), io.StringIO()
                    rc_rmf = app.cli_main([
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=rmguard',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={storage_json}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ], environ=env, stdout=out_rmf, stderr=err_rmf)
                    self.assertEqual(rc_rmf, 2)
                self.assertEqual([ln for ln in docker_log.read_text(encoding='utf-8').splitlines() if ln.startswith('rm -f ')], [])

                docker_log.write_text('', encoding='utf-8')
                out_rmok, err_rmok = io.StringIO(), io.StringIO()
                self.assertEqual(app.cli_main([
                    '--non-interactive', '--mode', 'storage-only',
                    '--set', 'deployment.project_name=rmguard',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={storage_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], environ=env, stdout=out_rmok, stderr=err_rmok), 0, err_rmok.getvalue())
                rm_cmds = [ln for ln in docker_log.read_text(encoding='utf-8').splitlines() if ln.startswith('rm -f ')]
                self.assertEqual(rm_cmds, ['rm -f cid-next-1'])
                self.assertNotIn('cid-pg-keep', ' '.join(rm_cmds))

                # (b) Pre-PUBLISH_TX failure on fresh root removes newly written FIRST_PUBLISH_TX cleanly.
                fresh_tx_root = dep / 'secrets' / 'freshtxfail'
                real_write_raw = sm._write_atomic_raw
                def fail_pub_tx(path, text):
                    if Path(path) == fresh_tx_root / sm.PUBLISH_TX:
                        raise OSError('disk full on PUBLISH_TX')
                    return real_write_raw(path, text)
                with patch.object(sm, '_write_atomic_raw', side_effect=fail_pub_tx):
                    out_ftx, err_ftx = io.StringIO(), io.StringIO()
                    rc_ftx = app.cli_main([
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=freshtxfail',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={storage_json}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ], environ=env, stdout=out_ftx, stderr=err_ftx)
                    self.assertEqual(rc_ftx, 2)
                self.assertFalse((fresh_tx_root / sm.FIRST_PUBLISH_TX).exists())

                # (c) Inline publish records rejecting '..', '.', '', and 'a\\b' filenames fail with INVALID_PUBLISH_RECORD.
                bad_rec_root = dep / 'secrets' / 'rmguard'
                bad_live_cmp = bad_rec_root / 'deploy-local.compose.yml'
                gen_keep = (bad_rec_root / sm.GENERATION_FILE).read_text(encoding='utf-8')
                sm.atomic_write(bad_rec_root / sm.GENERATION_FILE, json.dumps({'version': 1, 'complete': False, 'files': []}))
                for bad_fn in ('..', '.', '', 'a\\b'):
                    sm.atomic_write(bad_rec_root / sm.PUBLISH_TX, json.dumps({
                        'version': 1,
                        'kind': 'first-install',
                        'compose_path': str(bad_live_cmp),
                        'compose_present': False,
                        'files': {bad_fn: 'X=1\n'},
                    }))
                    with self.assertRaisesRegex(sm.Refusal, '^INVALID_PUBLISH_RECORD$'):
                        sm._reconcile_interrupted_publication(bad_rec_root, bad_live_cmp)
                (bad_rec_root / sm.PUBLISH_TX).unlink()
                sm.atomic_write(bad_rec_root / sm.GENERATION_FILE, gen_keep)

    def test_dl27_r25_missing_compose_file_and_fresh_dry_run_external_storage_guards(self):
        # Codex R24 P2-2 & P2-3: explicit missing compose.file refuses PROBE_FAILED before psql/state creation;
        # fresh-root external --dry-run enforces Compose-declared retained/external storage while respecting exclusions.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            psql_log = tmp / 'psql.calls'
            docker_log = tmp / 'docker.calls'
            write_psql_stub(bindir / 'psql', log=psql_log, log_style='user', include_engine_on_megaui=False)
            docker_cfg_json = tmp / 'docker-cfg.json'
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then\n'
                f'      if [ -f "{docker_cfg_json}" ]; then cat "{docker_cfg_json}"; else cat "$farg"; fi\n'
                '      exit 0\n'
                '    fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            web_f = write_secret(tmp / 'web.dsn', cfg['database.external_megaui_url'])
            init_f = write_secret(tmp / 'init.dsn', cfg['database.external_db_init_admin_url'])
            migr_f = write_secret(tmp / 'migr.dsn', cfg['database.external_migrator_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}
            absent_yml = tmp / 'absent.yml'

            base_storage = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    'mega2': {'image': 'mega2:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            active_cache_json = tmp / 'active-cache.json'
            active_cache_doc = json.loads(json.dumps(base_storage))
            active_cache_doc['volumes']['cache'] = {'external': True, 'name': 'cache'}
            active_cache_doc['services']['mega2']['volumes'] = [{'type': 'volume', 'source': 'cache', 'target': '/cache'}]
            active_cache_json.write_text(json.dumps(active_cache_doc), encoding='utf-8')

            pg_only_cache_json = tmp / 'pg-only-cache.json'
            pg_only_doc = json.loads(json.dumps(base_storage))
            pg_only_doc['volumes']['cache'] = {'external': True, 'name': 'cache'}
            pg_only_doc['services']['postgres']['volumes'] = [{'type': 'volume', 'source': 'cache', 'target': '/pgcache'}]
            pg_only_cache_json.write_text(json.dumps(pg_only_doc), encoding='utf-8')

            yaml_cache = tmp / 'cache.yml'
            yaml_cache.write_text(
                'services:\n'
                '  postgres:\n    image: postgres:18.7-alpine3.24\n'
                '  redis:\n    image: redis:8\n'
                '  rustfs:\n    image: rustfs:1\n'
                '  rustfs-init:\n    image: rustfs:1\n'
                '  mega2:\n    image: mega2:1\n'
                '    volumes:\n      - cache:/cache\n'
                'volumes:\n'
                '  cache:\n    external: true\n',
                encoding='utf-8',
            )
            megaui_init_cache = tmp / 'megaui-init-cache.json'
            megaui_init_doc = json.loads(json.dumps(base_storage))
            megaui_init_doc['volumes']['init-cache'] = {'external': True, 'name': 'init-cache'}
            megaui_init_doc['services']['website-db-init'] = {
                'image': 'dbinit:1',
                'volumes': [{'type': 'volume', 'source': 'init-cache', 'target': '/cache'}],
            }
            megaui_init_doc['services']['megaui-collab'] = {'image': 'collab:1'}
            megaui_init_doc['services']['megaui-next'] = {'image': 'web:1'}
            megaui_init_cache.write_text(json.dumps(megaui_init_doc), encoding='utf-8')

            with patch.dict(os.environ, env, clear=False):
                # 1. Codex R24 P2-2: explicit missing compose.file refuses PROBE_FAILED with 0 psql and 0 secrets dir created.
                for flags in (['--dry-run'], ['--print-config'], ['--print-config', '--dry-run']):
                    psql_log.write_text('', encoding='utf-8')
                    out_a, err_a = io.StringIO(), io.StringIO()
                    rc_a = app.cli_main([
                        '--non-interactive', '--mode', 'storage-only', *flags,
                        '--set', 'deployment.project_name=absentapp',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={absent_yml}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ], environ=env, stdout=out_a, stderr=err_a)
                    self.assertEqual(rc_a, 2)
                    self.assertEqual(json.loads(err_a.getvalue())['error']['code'], 'PROBE_FAILED')
                    self.assertEqual(psql_log.read_text(encoding='utf-8'), '')
                    self.assertFalse((dep / 'secrets' / 'absentapp').exists())

                    with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED:'):
                        sm.cli([
                            '--non-interactive', '-p', 'absentsm', '--deploy-dir', str(dep),
                            '--mode', 'storage-only', *flags,
                            '--set', 'database.mode=external',
                            '--set', f'compose.file={absent_yml}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ])
                    self.assertEqual(psql_log.read_text(encoding='utf-8'), '')
                    self.assertFalse((dep / 'secrets' / 'absentsm').exists())

                # Live install with missing explicit compose.file also fails BEFORE psql or project dir/lock creation.
                with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED:'):
                    sm.cli([
                        '--non-interactive', '-p', 'absentinst', '--deploy-dir', str(dep),
                        '--mode', 'storage-only',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={absent_yml}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])
                self.assertEqual(psql_log.read_text(encoding='utf-8'), '')
                self.assertFalse((dep / 'secrets' / 'absentinst').exists())

                # 2. Codex R24 P2-3: active external volume on fresh-root --dry-run refuses UNMANAGED_VOLUME (JSON & YAML).
                for src_tag, src_path, use_cfg in (
                    ('json', active_cache_json, False),
                    ('yaml', yaml_cache, True),
                ):
                    if use_cfg:
                        docker_cfg_json.write_text(json.dumps(active_cache_doc), encoding='utf-8')
                    else:
                        docker_cfg_json.unlink(missing_ok=True)
                    for dry_flags in (['--dry-run'], ['--print-config', '--dry-run']):
                        out_c, err_c = io.StringIO(), io.StringIO()
                        rc_c = app.cli_main([
                            '--non-interactive', '--mode', 'storage-only', *dry_flags,
                            '--set', f'deployment.project_name=extcache{src_tag}',
                            '--set', 'database.mode=external',
                            '--set', f'compose.file={src_path}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ], environ=env, stdout=out_c, stderr=err_c)
                        self.assertEqual(rc_c, 2, src_tag)
                        self.assertEqual(json.loads(err_c.getvalue())['error']['code'], 'UNMANAGED_VOLUME')
                        with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                            sm.cli([
                                '--non-interactive', '-p', f'extcache{src_tag}', '--deploy-dir', str(dep),
                                '--mode', 'storage-only', *dry_flags,
                                '--set', 'database.mode=external',
                                '--set', f'compose.file={src_path}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                            ])
                docker_cfg_json.unlink(missing_ok=True)

                # Excluded-service rules are preserved on fresh-root --dry-run (postgres excluded, prebuilt website-db-init excluded).
                for ok_case, ok_mode, ok_prebuilt, ok_src, ok_secs in (
                    ('pg_excluded', 'storage-only', False, pg_only_cache_json, []),
                    ('init_excluded_prebuilt', 'megaui', True, megaui_init_cache, ['--secret-file', f'database.external_megaui_url={web_f}']),
                ):
                    with self.subTest(ok_case=ok_case):
                        pb_args = ['--set', 'database.external_prebuilt=true'] if ok_prebuilt else []
                        out_ok, err_ok = io.StringIO(), io.StringIO()
                        rc_ok = app.cli_main([
                            '--non-interactive', '--mode', ok_mode, '--dry-run',
                            '--set', f'deployment.project_name=excl{ok_case}',
                            '--set', 'database.mode=external',
                            *pb_args,
                            '--set', f'compose.file={ok_src}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                            *ok_secs,
                        ], environ=env, stdout=out_ok, stderr=err_ok)
                        self.assertEqual(rc_ok, 0, err_ok.getvalue())
                        with patch('sys.stdout', new_callable=io.StringIO):
                            sm.cli([
                                '--non-interactive', '-p', f'excl{ok_case}', '--deploy-dir', str(dep),
                                '--mode', ok_mode, '--dry-run',
                                '--set', 'database.mode=external',
                                *pb_args,
                                '--set', f'compose.file={ok_src}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                                *ok_secs,
                            ])

                # Negative check: prebuilt=false in megaui makes website-db-init active, so init-cache MUST refuse UNMANAGED_VOLUME on --dry-run.
                out_npb, err_npb = io.StringIO(), io.StringIO()
                rc_npb = app.cli_main([
                    '--non-interactive', '--mode', 'megaui', '--dry-run',
                    '--set', 'deployment.project_name=exclactiveinit',
                    '--set', 'database.mode=external',
                    '--set', 'database.external_prebuilt=false',
                    '--set', f'compose.file={megaui_init_cache}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--secret-file', f'database.external_megaui_url={web_f}',
                    '--secret-file', f'database.external_db_init_admin_url={init_f}',
                    '--secret-file', f'database.external_migrator_url={migr_f}',
                ], environ=env, stdout=out_npb, stderr=err_npb)
                self.assertEqual(rc_npb, 2)
                self.assertEqual(json.loads(err_npb.getvalue())['error']['code'], 'UNMANAGED_VOLUME')

    def test_dl27_r26_ordinary_named_vol_crlf_rollback_yaml_anchors_and_dry_ownership(self):
        # Codex R25 P2-1/P2-2 & Claude R25 P2-1/P2-2.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            unfiltered_vols = tmp / 'unfiltered-vols.txt'
            write_psql_stub(bindir / 'psql')
            docker_cfg_json = tmp / 'docker-cfg.json'
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then\n'
                '  case "$*" in\n'
                '    *--filter*) exit 0 ;;\n'
                f'    *) if [ -f "{unfiltered_vols}" ]; then cat "{unfiltered_vols}"; fi; exit 0 ;;\n'
                '  esac\n'
                'fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then\n'
                f'      if [ -f "{docker_cfg_json}" ]; then cat "{docker_cfg_json}"; else cat "$farg"; fi\n'
                '      exit 0\n'
                '    fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}

            base_storage = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            active_ord = json.loads(json.dumps(base_storage))
            active_ord['volumes']['cache'] = {'name': 'dl27_cache'}
            active_ord['services']['mega2']['volumes'] = [{'type': 'volume', 'source': 'cache', 'target': '/cache'}]
            active_ord_json = tmp / 'active-ord.json'
            active_ord_json.write_text(json.dumps(active_ord), encoding='utf-8')

            pg_ord = json.loads(json.dumps(base_storage))
            pg_ord['volumes']['cache'] = {'name': 'dl27_cache'}
            pg_ord['services']['postgres']['volumes'] = [{'type': 'volume', 'source': 'cache', 'target': '/pgcache'}]
            pg_ord_json = tmp / 'pg-ord.json'
            pg_ord_json.write_text(json.dumps(pg_ord), encoding='utf-8')

            shared_ord = json.loads(json.dumps(base_storage))
            shared_ord['volumes']['shared'] = {}
            shared_ord['services']['postgres']['volumes'] = [{'type': 'volume', 'source': 'shared', 'target': '/var/lib/postgresql'}]
            shared_ord['services']['mega2']['volumes'] = [{'type': 'volume', 'source': 'shared', 'target': '/shared'}]
            shared_ord_json = tmp / 'shared-ord.json'
            shared_ord_json.write_text(json.dumps(shared_ord), encoding='utf-8')

            storage_json = tmp / 'storage.json'
            storage_json.write_text(json.dumps(base_storage), encoding='utf-8')

            with patch.dict(os.environ, env, clear=False):
                # 1. Codex R25 P2-1: ordinary named volume {"name": "dl27_cache"} in unfiltered listing refuses UNMANAGED_VOLUME on active dry-run and install,
                # while postgres-only succeeds on BOTH dry-run and install.
                unfiltered_vols.write_text('dl27_cache\n', encoding='utf-8')
                out_ao, err_ao = io.StringIO(), io.StringIO()
                rc_ao = app.cli_main([
                    '--non-interactive', '--mode', 'storage-only', '--dry-run',
                    '--set', 'deployment.project_name=dl27',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={active_ord_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], environ=env, stdout=out_ao, stderr=err_ao)
                self.assertEqual(rc_ao, 2)
                self.assertEqual(json.loads(err_ao.getvalue())['error']['code'], 'UNMANAGED_VOLUME')
                with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                    sm.cli([
                        '--non-interactive', '-p', 'dl27', '--deploy-dir', str(dep),
                        '--mode', 'storage-only', '--dry-run',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={active_ord_json}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])
                with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                    sm.cli([
                        '--non-interactive', '-p', 'dl27', '--deploy-dir', str(dep),
                        '--mode', 'storage-only',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={active_ord_json}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])

                out_po, err_po = io.StringIO(), io.StringIO()
                rc_po = app.cli_main([
                    '--non-interactive', '--mode', 'storage-only', '--dry-run',
                    '--set', 'deployment.project_name=dl27pg',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={pg_ord_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], environ=env, stdout=out_po, stderr=err_po)
                self.assertEqual(rc_po, 0, err_po.getvalue())
                with patch('sys.stdout', new_callable=io.StringIO):
                    sm.cli([
                        '--non-interactive', '-p', 'dl27pg', '--deploy-dir', str(dep),
                        '--mode', 'storage-only', '--dry-run',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={pg_ord_json}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])
                sm.cli([
                    '--non-interactive', '-p', 'dl27pg', '--deploy-dir', str(dep),
                    '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={pg_ord_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ])
                unfiltered_vols.unlink(missing_ok=True)

                # 2. Claude R25 P2-2: dry-run volume ownership check refuses AMBIGUOUS_VOLUME_OWNERSHIP across app.cli_main and sm.cli.
                out_ow, err_ow = io.StringIO(), io.StringIO()
                rc_ow = app.cli_main([
                    '--non-interactive', '--mode', 'storage-only', '--dry-run',
                    '--set', 'deployment.project_name=ownproj',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={shared_ord_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], environ=env, stdout=out_ow, stderr=err_ow)
                self.assertEqual(rc_ow, 2)
                self.assertEqual(json.loads(err_ow.getvalue())['error']['code'], 'AMBIGUOUS_VOLUME_OWNERSHIP')
                with self.assertRaisesRegex(sm.Refusal, '^AMBIGUOUS_VOLUME_OWNERSHIP:'):
                    sm.cli([
                        '--non-interactive', '-p', 'ownproj', '--deploy-dir', str(dep),
                        '--mode', 'storage-only', '--dry-run',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={shared_ord_json}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])

                # 3. Claude R25 P2-1: YAML alias/anchor/tag on service keys hiding mega2-migrator refuse EXTERNAL_PG_MISSING_MEGA2_MIGRATOR_URL on BOTH dry-run and install.
                migr_merged = json.loads(json.dumps(base_storage))
                migr_merged['services']['mega2-migrator'] = {'image': 'mega2-migrator:1'}
                docker_cfg_json.write_text(json.dumps(migr_merged), encoding='utf-8')
                for ytag, ysrc in (
                    ('alias', 'x-m: &m mega2-migrator\nservices:\n  postgres:\n    image: p\n  redis:\n    image: r\n  rustfs:\n    image: rf\n  rustfs-init:\n    image: ri\n  mega2:\n    image: m2\n  *m :\n    image: mm\n'),
                    ('anchor', 'services:\n  postgres:\n    image: p\n  redis:\n    image: r\n  rustfs:\n    image: rf\n  rustfs-init:\n    image: ri\n  mega2:\n    image: m2\n  &a mega2-migrator:\n    image: mm\n'),
                    ('tag', 'services:\n  postgres:\n    image: p\n  redis:\n    image: r\n  rustfs:\n    image: rf\n  rustfs-init:\n    image: ri\n  mega2:\n    image: m2\n  !!str mega2-migrator:\n    image: mm\n'),
                ):
                    ypath = tmp / f'mig-{ytag}.yml'
                    ypath.write_text(ysrc, encoding='utf-8')
                    for flags in (['--dry-run'], []):
                        out_y, err_y = io.StringIO(), io.StringIO()
                        rc_y = app.cli_main([
                            '--non-interactive', '--mode', 'storage-only', *flags,
                            '--set', f'deployment.project_name=ymig{ytag}',
                            '--set', 'database.mode=external',
                            '--set', f'compose.file={ypath}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ], environ=env, stdout=out_y, stderr=err_y)
                        self.assertEqual(rc_y, 2, (ytag, flags))
                        self.assertEqual(json.loads(err_y.getvalue())['error']['code'], 'EXTERNAL_PG_MISSING_MEGA2_MIGRATOR_URL')
                        with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_MISSING_MEGA2_MIGRATOR_URL$'):
                            sm.cli([
                                '--non-interactive', '-p', f'ymig{ytag}', '--deploy-dir', str(dep),
                                '--mode', 'storage-only', *flags,
                                '--set', 'database.mode=external',
                                '--set', f'compose.file={ypath}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                            ])
                docker_cfg_json.unlink(missing_ok=True)

                # 4. Codex R25 P2-2: CRLF deploy-local.compose.yml and CRLF mega2.env preserve exact raw bytes on BOTH exception rollback AND crash recovery.
                sm.cli([
                    '--non-interactive', '-p', 'crlfproj', '--deploy-dir', str(dep),
                    '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={storage_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ])
                crlf_root = dep / 'secrets' / 'crlfproj'
                crlf_cmp = crlf_root / 'deploy-local.compose.yml'
                crlf_env = crlf_root / 'mega2.env'
                crlf_cmp_bytes = crlf_cmp.read_bytes().replace(b'\n', b'\r\n')
                crlf_env_bytes = crlf_env.read_bytes().replace(b'\n', b'\r\n')
                crlf_cmp.write_bytes(crlf_cmp_bytes)
                crlf_cmp.chmod(0o600)
                crlf_env.write_bytes(crlf_env_bytes)
                crlf_env.chmod(0o600)
                self.assertIn(b'\r\n', crlf_cmp.read_bytes())
                self.assertIn(b'\r\n', crlf_env.read_bytes())

                # 4a. One-shot OSError on live compose atomic_write restores exact CRLF bytes.
                real_atomic = sm.atomic_write
                hit_once = {'done': False}
                def fail_live_cmp(path, data):
                    if Path(path) == crlf_cmp and not hit_once['done']:
                        hit_once['done'] = True
                        raise OSError('injected write failure')
                    return real_atomic(path, data)
                with patch.object(sm, 'atomic_write', side_effect=fail_live_cmp), \
                        self.assertRaises(OSError):
                    sm.cli([
                        '--non-interactive', '-p', 'crlfproj', '--deploy-dir', str(dep),
                        '--mode', 'storage-only',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={storage_json}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])
                self.assertEqual(crlf_cmp.read_bytes(), crlf_cmp_bytes)
                self.assertEqual(crlf_env.read_bytes(), crlf_env_bytes)

                # 4b. Subprocess os._exit(99) at live compose atomic_write + crash recovery restores exact CRLF bytes.
                crash_crlf = (
                    'import os, pathlib, sys\n'
                    'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                    'from deploy_local.py import secrets_mgr as sm\n'
                    'orig = sm.atomic_write\n'
                    'target = pathlib.Path(sys.argv[2])\n'
                    'def boom(p, d):\n'
                    '    if pathlib.Path(p) == target:\n'
                    '        os._exit(99)\n'
                    '    return orig(p, d)\n'
                    'sm.atomic_write = boom\n'
                    'sm.cli(sys.argv[3:])\n'
                )
                crashed_c = subprocess.run([
                    sys.executable, '-I', '-B', '-c', crash_crlf, str(STAGE), str(crlf_cmp),
                    '--non-interactive', '-p', 'crlfproj', '--deploy-dir', str(dep),
                    '--mode', 'storage-only', '--set', 'database.mode=external',
                    '--set', f'compose.file={storage_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], cwd=str(STAGE), env=env, capture_output=True, text=True, check=False)
                self.assertEqual(crashed_c.returncode, 99, crashed_c.stderr)
                sm._reconcile_interrupted_publication(crlf_root, crlf_cmp)
                self.assertEqual(crlf_cmp.read_bytes(), crlf_cmp_bytes)
                self.assertEqual(crlf_env.read_bytes(), crlf_env_bytes)

                # 4c. Codex R28 P2-2: CRLF reinstall with one-shot OSError on _replace_path for live mega2.env + os._exit(99) on _restore_live_generation.
                real_replace = sm._replace_path
                hit_rep = {'done': False}
                def fail_live_mega2_replace(src, dst):
                    if Path(dst) == crlf_env and not hit_rep['done']:
                        hit_rep['done'] = True
                        raise OSError('injected _replace_path failure on mega2.env')
                    return real_replace(src, dst)
                with patch.object(sm, '_replace_path', side_effect=fail_live_mega2_replace), \
                        self.assertRaises(OSError):
                    sm.cli([
                        '--non-interactive', '-p', 'crlfproj', '--deploy-dir', str(dep),
                        '--mode', 'storage-only',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={storage_json}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])
                self.assertEqual(crlf_cmp.read_bytes(), crlf_cmp_bytes)
                self.assertEqual(crlf_env.read_bytes(), crlf_env_bytes)
                self.assertEqual(json.loads((crlf_root / '.generation.json').read_text(encoding='utf-8'))['complete'], True)

                crash_rep_restore = (
                    'import os, pathlib, sys\n'
                    'sys.path.insert(0, str(pathlib.Path(sys.argv[1]) / "scripts"))\n'
                    'from deploy_local.py import secrets_mgr as sm\n'
                    'target = pathlib.Path(sys.argv[2])\n'
                    'orig_rep = sm._replace_path\n'
                    'seen = [False]\n'
                    'def fail_rep(src, dst):\n'
                    '    if pathlib.Path(dst) == target and not seen[0]:\n'
                    '        seen[0] = True\n'
                    '        raise OSError("injected _replace_path failure")\n'
                    '    return orig_rep(src, dst)\n'
                    'sm._replace_path = fail_rep\n'
                    'sm._restore_live_generation = lambda *a, **kw: os._exit(99)\n'
                    'sm.cli(sys.argv[3:])\n'
                )
                crashed_rep = subprocess.run([
                    sys.executable, '-I', '-B', '-c', crash_rep_restore, str(STAGE), str(crlf_env),
                    '--non-interactive', '-p', 'crlfproj', '--deploy-dir', str(dep),
                    '--mode', 'storage-only', '--set', 'database.mode=external',
                    '--set', f'compose.file={storage_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], cwd=str(STAGE), env=env, capture_output=True, text=True, check=False)
                self.assertEqual(crashed_rep.returncode, 99, crashed_rep.stderr)
                self.assertTrue((crlf_root / sm.PUBLISH_TX).exists())
                sm._reconcile_interrupted_publication(crlf_root, crlf_cmp)
                self.assertFalse((crlf_root / sm.PUBLISH_TX).exists())
                self.assertEqual(crlf_cmp.read_bytes(), crlf_cmp_bytes)
                self.assertEqual(crlf_env.read_bytes(), crlf_env_bytes)

                # 5. Codex R28 P2-1: JSON compose with service extends bypasses static JSON fast-path so populated /data bind refuses UNMANAGED_VOLUME.
                ext_data_dir = tmp / 'extends-data'
                ext_data_dir.mkdir(mode=0o700)
                (ext_data_dir / 'sentinel').write_text('nonempty', encoding='utf-8')
                common_json = tmp / 'common.json'
                common_json.write_text(json.dumps({
                    'services': {
                        'engine': {'volumes': [{'type': 'bind', 'source': str(ext_data_dir), 'target': '/var/lib/mega2'}]},
                    },
                }), encoding='utf-8')
                extends_json = tmp / 'extends.json'
                extends_json.write_text(json.dumps({
                    'services': {
                        'postgres': {}, 'redis': {}, 'rustfs': {}, 'rustfs-init': {},
                        'mega2': {'extends': {'file': str(common_json), 'service': 'engine'}},
                    },
                }), encoding='utf-8')
                extends_merged = json.loads(json.dumps(base_storage))
                extends_merged['services']['mega2']['volumes'] = [
                    {'type': 'bind', 'source': str(ext_data_dir), 'target': '/var/lib/mega2'},
                ]
                docker_cfg_json.write_text(json.dumps(extends_merged), encoding='utf-8')
                out_ex, err_ex = io.StringIO(), io.StringIO()
                rc_ex = app.cli_main([
                    '--non-interactive', '--mode', 'storage-only', '--dry-run',
                    '--set', 'deployment.project_name=extproj',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={extends_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], environ=env, stdout=out_ex, stderr=err_ex)
                self.assertEqual(rc_ex, 2, err_ex.getvalue())
                self.assertEqual(json.loads(err_ex.getvalue())['error']['code'], 'UNMANAGED_VOLUME')
                with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                    sm.cli([
                        '--non-interactive', '-p', 'extproj', '--deploy-dir', str(dep),
                        '--mode', 'storage-only', '--dry-run',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={extends_json}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])
                docker_cfg_json.unlink(missing_ok=True)

    def test_dl27_r27_json_interpolation_parity_and_docker_unavailable(self):
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            empty_bindir = tmp / 'empty-bin'
            empty_bindir.mkdir()
            unfiltered_vols = tmp / 'unfiltered-vols.txt'
            vol_rc_file = tmp / 'vol-rc.txt'
            for bdir in (bindir, empty_bindir):
                write_psql_stub(bdir / 'psql')
            docker_cfg_json = tmp / 'docker-cfg.json'
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then\n'
                f'  if [ -f "{vol_rc_file}" ]; then exit 1; fi\n'
                '  case "$*" in\n'
                '    *--filter*) exit 0 ;;\n'
                f'    *) if [ -f "{unfiltered_vols}" ]; then cat "{unfiltered_vols}"; fi; exit 0 ;;\n'
                '  esac\n'
                'fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then\n'
                f'      if [ -f "{docker_cfg_json}" ]; then cat "{docker_cfg_json}"; else cat "$farg"; fi\n'
                '      exit 0\n'
                '    fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}

            resolved_ord = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1', 'volumes': [{'type': 'volume', 'source': 'cache', 'target': '/cache'}]},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}, 'cache': {'name': 'dl27_cache'}},
            }
            interp_ord = json.loads(json.dumps(resolved_ord))
            interp_ord['volumes']['cache'] = {'name': '${DL27_CACHE:-dl27_cache}'}
            interp_json = tmp / 'interp-ord.json'
            interp_json.write_text(json.dumps(interp_ord), encoding='utf-8')
            docker_cfg_json.write_text(json.dumps(resolved_ord), encoding='utf-8')
            unfiltered_vols.write_text('dl27_cache\n', encoding='utf-8')

            # 1. Codex R27 P2-1: JSON Compose interpolation forces docker compose config so --dry-run and install match on UNMANAGED_VOLUME.
            with patch.dict(os.environ, env, clear=False):
                out_i, err_i = io.StringIO(), io.StringIO()
                rc_i = app.cli_main([
                    '--non-interactive', '--mode', 'storage-only', '--dry-run',
                    '--set', 'deployment.project_name=dl27interp',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={interp_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], environ=env, stdout=out_i, stderr=err_i)
                self.assertEqual(rc_i, 2)
                self.assertEqual(json.loads(err_i.getvalue())['error']['code'], 'UNMANAGED_VOLUME')
                with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                    sm.cli([
                        '--non-interactive', '-p', 'dl27interp', '--deploy-dir', str(dep),
                        '--mode', 'storage-only', '--dry-run',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={interp_json}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])
                with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                    sm.cli([
                        '--non-interactive', '-p', 'dl27interp', '--deploy-dir', str(dep),
                        '--mode', 'storage-only',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={interp_json}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])

            # 2. Claude R27 P2-1: unreachable Docker daemon or missing docker binary refuses DOCKER_UNAVAILABLE (naming docker volume ls) across app & sm.
            plain_json = tmp / 'plain.json'
            plain_doc = json.loads(json.dumps(resolved_ord))
            plain_doc['volumes'].pop('cache', None)
            plain_doc['services']['mega2'].pop('volumes', None)
            plain_json.write_text(json.dumps(plain_doc), encoding='utf-8')
            docker_cfg_json.unlink(missing_ok=True)
            unfiltered_vols.unlink(missing_ok=True)

            # Daemon down (`docker volume ls` exits 1) and missing docker on PATH (empty_bindir only).
            for label, mode_env, setup_fn in (
                ('daemon_down', env, lambda: vol_rc_file.write_text('1', encoding='utf-8')),
                ('no_docker', {'PATH': f'{empty_bindir}', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}, lambda: None),
            ):
                vol_rc_file.unlink(missing_ok=True)
                setup_fn()
                with self.subTest(docker_err=label), patch.dict(os.environ, mode_env, clear=False):
                    out_d, err_d = io.StringIO(), io.StringIO()
                    rc_d = app.cli_main([
                        '--non-interactive', '--mode', 'storage-only', '--dry-run',
                        '--set', f'deployment.project_name=dl27nodocker{label}',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={plain_json}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ], environ=mode_env, stdout=out_d, stderr=err_d)
                    self.assertEqual(rc_d, 2, (label, err_d.getvalue()))
                    err_obj = json.loads(err_d.getvalue())['error']
                    self.assertEqual(err_obj['code'], 'DOCKER_UNAVAILABLE')
                    self.assertIn('docker volume ls', err_obj['message'])
                    with self.assertRaisesRegex(sm.Refusal, '^DOCKER_UNAVAILABLE:') as exc_ctx:
                        sm.cli([
                            '--non-interactive', '-p', f'dl27nodocker{label}', '--deploy-dir', str(dep),
                            '--mode', 'storage-only', '--dry-run',
                            '--set', 'database.mode=external',
                            '--set', f'compose.file={plain_json}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ])
                    self.assertIn('docker volume ls', exc_ctx.exception.message or '')

    def test_dl27_r28_missing_implicit_compose_rel_bind_odd_dollar_nginx_and_pmax(self):
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql')
            docker_cfg_json = tmp / 'docker-cfg.json'
            unfiltered_vols = tmp / 'unfiltered-vols.txt'
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then\n'
                '  case "$*" in\n'
                '    *--filter*) exit 0 ;;\n'
                f'    *) if [ -f "{unfiltered_vols}" ]; then cat "{unfiltered_vols}"; fi; exit 0 ;;\n'
                '  esac\n'
                'fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then\n'
                f'      if [ -f "{docker_cfg_json}" ]; then cat "{docker_cfg_json}"; fi\n'
                '      exit 0\n'
                '    fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            dep = tmp / 'dep'
            empty_cwd = tmp / 'empty-cwd'
            empty_cwd.mkdir()
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}

            # 1. Codex R27 P2-1: missing implicit Compose template refuses PROBE_FAILED on standalone --dry-run and app --dry-run,
            # while plain --print-config succeeds from an empty CWD.
            prev_cwd = os.getcwd()
            try:
                os.chdir(empty_cwd)
                with patch.dict(os.environ, env, clear=False):
                    with patch('sys.stdout', new_callable=io.StringIO) as pc_out:
                        sm.cli([
                            '--non-interactive', '-p', 'dl27missing', '--deploy-dir', str(dep),
                            '--mode', 'storage-only', '--print-config',
                            '--set', 'database.mode=external',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ])
                    self.assertIn('"database.mode": "external"', pc_out.getvalue())
                    with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED:'):
                        sm.cli([
                            '--non-interactive', '-p', 'dl27missing', '--deploy-dir', str(dep),
                            '--mode', 'storage-only', '--dry-run',
                            '--set', 'database.mode=external',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ])
                    out_m, err_m = io.StringIO(), io.StringIO()
                    rc_m = app.cli_main([
                        '--non-interactive', '--mode', 'storage-only', '--dry-run',
                        '--set', 'deployment.project_name=dl27missing',
                        '--set', 'database.mode=external',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ], environ=env, stdout=out_m, stderr=err_m)
                    self.assertEqual(rc_m, 2)
                    self.assertEqual(json.loads(err_m.getvalue())['error']['code'], 'PROBE_FAILED')

                    # 2. Codex R27 P2-2 + Claude R29 P2-2: JSON Compose relative bind mounts (long & short including ./, ../, and bare subdir/) resolve against compose file dir,
                    # NOT process CWD (both populated-source/empty-CWD -> UNMANAGED_VOLUME and populated-CWD/empty-source -> OK).
                    nested_parent = tmp / 'nested'
                    nested_parent.mkdir()
                    src_dir = nested_parent / 'src-dir'
                    src_dir.mkdir()
                    src_rel = src_dir / 'retained'
                    src_rel.mkdir()
                    src_sub_parent = src_dir / 'sub_base'
                    src_sub_parent.mkdir()
                    src_sub = src_sub_parent / 'sub'
                    src_sub.mkdir()
                    src_up = nested_parent / 'retained_parent'
                    src_up.mkdir()
                    cwd_rel = empty_cwd / 'retained'
                    cwd_rel.mkdir()
                    cwd_sub_parent = empty_cwd / 'sub_base'
                    cwd_sub_parent.mkdir()
                    cwd_sub = cwd_sub_parent / 'sub'
                    cwd_sub.mkdir()
                    cwd_up = tmp / 'retained_parent'
                    cwd_up.mkdir()

                    for syntax, m_entry, s_dir, c_dir in (
                        ('long', {'type': 'bind', 'source': './retained', 'target': '/var/lib/mega2'}, src_rel, cwd_rel),
                        ('short', './retained:/var/lib/mega2', src_rel, cwd_rel),
                        ('short_parent', '../retained_parent:/var/lib/mega2', src_up, cwd_up),
                        ('short_sub', 'sub_base/sub:/var/lib/mega2', src_sub, cwd_sub),
                    ):
                        rel_doc = {
                            'services': {
                                'postgres': {'image': 'postgres:18.7-alpine3.24'},
                                'redis': {'image': 'redis:8'},
                                'rustfs': {'image': 'rustfs:1'},
                                'rustfs-init': {'image': 'rustfs:1'},
                                **upgrade_jobs(),
                                'mega2': {'image': 'mega2:1', 'volumes': [m_entry]},
                            },
                            'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
                        }
                        rel_json = src_dir / f'rel-{syntax}.json'
                        rel_json.write_text(json.dumps(rel_doc), encoding='utf-8')
                        resolved_rel = json.loads(json.dumps(rel_doc))
                        resolved_rel['services']['mega2']['volumes'] = [{'type': 'bind', 'source': str(s_dir), 'target': '/var/lib/mega2'}]
                        docker_cfg_json.write_text(json.dumps(resolved_rel), encoding='utf-8')

                        # Case 2a: populated source dir, empty CWD -> UNMANAGED_VOLUME on both dry-run and install.
                        (s_dir / 'data.bin').write_text('nonempty', encoding='utf-8')
                        (c_dir / 'data.bin').unlink(missing_ok=True)
                        for extra in (['--dry-run'], []):
                            with self.subTest(rel_case='pop_src', syntax=syntax, extra=extra):
                                with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                                    sm.cli([
                                        '--non-interactive', '-p', f'dl27rel{syntax}', '--deploy-dir', str(dep),
                                        '--mode', 'storage-only', *extra,
                                        '--set', 'database.mode=external',
                                        '--set', f'compose.file={rel_json}',
                                        '--secret-file', f'database.external_mega2_url={app_f}',
                                        '--secret-file', f'database.external_admin_url={adm_f}',
                                    ])
                        # Case 2b: populated CWD dir, empty source dir -> succeeds on dry-run.
                        (s_dir / 'data.bin').unlink()
                        (c_dir / 'data.bin').write_text('cwd-only', encoding='utf-8')
                        with patch('sys.stdout', new_callable=io.StringIO):
                            sm.cli([
                                '--non-interactive', '-p', f'dl27relok{syntax}', '--deploy-dir', str(dep),
                                '--mode', 'storage-only', '--dry-run',
                                '--set', 'database.mode=external',
                                '--set', f'compose.file={rel_json}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                            ])
                        (c_dir / 'data.bin').unlink()

                    # 3. Claude R27 P2-2: odd run of `$` ($$${DL27_ODD:-dl27_odd}) invokes docker compose config.
                    odd_resolved = {
                        'services': {
                            'postgres': {'image': 'postgres:18.7-alpine3.24'},
                            'redis': {'image': 'redis:8'},
                            'rustfs': {'image': 'rustfs:1'},
                            'rustfs-init': {'image': 'rustfs:1'},
                            **upgrade_jobs(),
                            'mega2': {'image': 'mega2:1', 'volumes': [{'type': 'volume', 'source': 'cache', 'target': '/cache'}]},
                        },
                        'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}, 'cache': {'name': 'dl27_odd'}},
                    }
                    odd_src = json.loads(json.dumps(odd_resolved))
                    odd_src['volumes']['cache'] = {'name': '$$${DL27_ODD:-dl27_odd}'}
                    odd_json = tmp / 'odd.json'
                    odd_json.write_text(json.dumps(odd_src), encoding='utf-8')
                    docker_cfg_json.write_text(json.dumps(odd_resolved), encoding='utf-8')
                    unfiltered_vols.write_text('dl27_odd\n', encoding='utf-8')
                    with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                        sm.cli([
                            '--non-interactive', '-p', 'dl27odd', '--deploy-dir', str(dep),
                            '--mode', 'storage-only', '--dry-run',
                            '--set', 'database.mode=external',
                            '--set', f'compose.file={odd_json}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ])
                    unfiltered_vols.unlink(missing_ok=True)
                    docker_cfg_json.unlink(missing_ok=True)
            finally:
                os.chdir(prev_cwd)

            # 4. Claude R27 P1-2: retained_mounts scopes all-services bind check strictly to external mode;
            # local mode ignores non-empty read-only binds on megaui-next / docs-sidecar / nginx in preflight & stage_wipe,
            # while external mode exempts non-symlink nginx gateway binds and rejects symlinked nginx config binds.
            nonempty_extra = tmp / 'nonempty-extra'
            nonempty_extra.mkdir()
            (nonempty_extra / 'asset.txt').write_text('asset', encoding='utf-8')
            gw_conf = tmp / 'default.conf'
            gw_conf.write_text('server {}\n', encoding='utf-8')
            gw_link = tmp / 'default.conf.link'
            gw_link.symlink_to(gw_conf)
            for svc, tgt in (
                ('megaui-next', '/app/public/brand'),
                ('docs-sidecar', '/usr/share/nginx/html'),
                ('nginx', '/etc/nginx/snippets'),
            ):
                loc_model = {
                    'services': {
                        'postgres': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
                        'redis': {}, 'rustfs': {}, 'rustfs-init': {}, 'mega2': {},
                        'megaui-next': {}, 'megaui-collab': {}, 'website-db-init': {},
                        svc: {'volumes': [{'type': 'bind', 'source': str(nonempty_extra), 'target': tgt, 'read_only': True}]},
                    },
                    'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
                }
                loc_vals = {'deployment.mode': 'megaui', 'paths.postgres_dir': '', 'paths.rustfs_dir': ''}
                self.assertFalse(sm.retained_mounts(loc_model, loc_vals))
                loc_json = tmp / f'loc-{svc}.json'
                loc_json.write_text(json.dumps(loc_model), encoding='utf-8')
                loc_root = dep / 'secrets' / f'loc-{svc}'
                loc_stg = tmp / f'loc-stg-{svc}'
                loc_stg.mkdir(mode=0o700)
                with patch.object(sm, 'inspect_volumes', return_value=False):
                    sm.preflight([str(loc_root), 'megaui', 'postgres:5432', 'create', '', '', str(loc_json)])
                    sm.stage_wipe([str(loc_stg), 'megaui', 'postgres:5432', '', '', str(loc_json), str(loc_stg / 'out.yml')])

            ext_vals = dict(cfg, **{'deployment.mode': 'storage-only', 'database.mode': 'external'})
            ext_nginx_ok = {
                'services': {
                    'postgres': {}, 'redis': {}, 'rustfs': {}, 'rustfs-init': {}, 'mega2': {},
                    'nginx': {'volumes': [{'type': 'bind', 'source': str(gw_conf), 'target': '/etc/nginx/conf.d/default.conf'}]},
                },
            }
            self.assertFalse(sm.retained_mounts(ext_nginx_ok, ext_vals))
            ext_nginx_bad = {
                'services': {
                    'postgres': {}, 'redis': {}, 'rustfs': {}, 'rustfs-init': {}, 'mega2': {},
                    'nginx': {'volumes': [{'type': 'bind', 'source': str(gw_conf), 'target': '/etc/nginx/snippets'}]},
                },
            }
            self.assertTrue(sm.retained_mounts(ext_nginx_bad, ext_vals))
            ext_nginx_sym = {
                'services': {
                    'postgres': {}, 'redis': {}, 'rustfs': {}, 'rustfs-init': {}, 'mega2': {},
                    'nginx': {'volumes': [{'type': 'bind', 'source': str(gw_link), 'target': '/etc/nginx/conf.d/default.conf'}]},
                },
            }
            with self.assertRaisesRegex(sm.Refusal, '^UNSAFE_BIND$'):
                sm.retained_mounts(ext_nginx_sym, ext_vals)

            # Claude R52 P1-2: local-mode read-write nginx regular-file config binds preserve base behavior
            # (retained=False, preflight create + stage_wipe pass), while external mode flags them retained=True.
            for rw_idx, rw_tgt in enumerate((
                '/etc/nginx/snippets/extra.conf',
                '/etc/nginx/conf.d/extra.conf',
                '/etc/nginx/mime.types',
            )):
                rw_loc_model = {
                    'services': {
                        'postgres': {'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
                        'redis': {}, 'rustfs': {}, 'rustfs-init': {}, 'mega2': {},
                        'megaui-next': {}, 'megaui-collab': {}, 'website-db-init': {},
                        'nginx': {'volumes': [{'type': 'bind', 'source': str(gw_conf), 'target': rw_tgt}]},
                    },
                    'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
                }
                rw_loc_vals = {'deployment.mode': 'megaui', 'paths.postgres_dir': '', 'paths.rustfs_dir': ''}
                self.assertFalse(sm.retained_mounts(rw_loc_model, rw_loc_vals), rw_tgt)
                rw_loc_json = tmp / f'loc-nginx-rw-{rw_idx}.json'
                rw_loc_json.write_text(json.dumps(rw_loc_model), encoding='utf-8')
                rw_loc_root = dep / 'secrets' / f'loc-nginx-rw-{rw_idx}'
                rw_loc_stg = tmp / f'loc-nginx-rw-stg-{rw_idx}'
                rw_loc_stg.mkdir(mode=0o700)
                with patch.object(sm, 'inspect_volumes', return_value=False):
                    sm.preflight([str(rw_loc_root), 'megaui', 'postgres:5432', 'create', '', '', str(rw_loc_json)])
                    sm.stage_wipe([str(rw_loc_stg), 'megaui', 'postgres:5432', '', '', str(rw_loc_json), str(rw_loc_stg / 'out.yml')])
                rw_ext_model = {
                    'services': {
                        'postgres': {}, 'redis': {}, 'rustfs': {}, 'rustfs-init': {}, 'mega2': {},
                        'nginx': {'volumes': [{'type': 'bind', 'source': str(gw_conf), 'target': rw_tgt}]},
                    },
                }
                self.assertTrue(sm.retained_mounts(rw_ext_model, ext_vals), rw_tgt)

            # 5. Claude R27 P2-1: PATH_MAX boundary exercises _open_stage_fd, _replace_path, _unlink_path, and _write_atomic_raw mkstemp fallback.
            pmax = os.pathconf(str(tmp), 'PC_PATH_MAX')
            p_base = tmp / 'pmax'
            p_base.mkdir(mode=0o700)
            target_len = pmax - 1 - len(os.fsencode('deploy-local.compose.yml')) - len(os.fsencode('/secrets/p'))
            cur_dep = p_base.resolve()
            while target_len - len(os.fsencode(str(cur_dep))) > 155:
                cur_dep = cur_dep / ('a' * 150)
            rem = target_len - len(os.fsencode(str(cur_dep))) - 1
            cur_dep = cur_dep / ('a' * rem)
            long_root = cur_dep / 'secrets' / 'p'
            long_root.mkdir(parents=True, mode=0o700)
            sm.publish(long_root, {
                'rustfs-init': {'RUSTFS_ACCESS_KEY': 'ak1', 'RUSTFS_SECRET_KEY': 'sk1'},
                'mega2': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:pw1@pg.invalid:5432/mega2'},
            })
            long_cmp = long_root / 'deploy-local.compose.yml'
            sm.atomic_write(long_cmp, '{"services":{}}\n')
            snap_long = sm._snapshot_live_generation(long_root, long_cmp)
            # Trigger rollback during publish on mega2.env after rustfs-init.env is staged in .publish-stage.pending.
            orig_os_replace = os.replace
            def fail_m2_replace(src, dst, *a, **kw):
                if os.path.basename(os.fspath(dst)) == 'mega2.env' and sm.PUBLISH_LIVE_STAGE_DIR in os.fspath(src):
                    raise OSError('injected pmax publish failure')
                return orig_os_replace(src, dst, *a, **kw)
            with patch.object(sm.os, 'replace', side_effect=fail_m2_replace), self.assertRaises(OSError):
                sm.publish(long_root, {
                    'rustfs-init': {'RUSTFS_ACCESS_KEY': 'ak2', 'RUSTFS_SECRET_KEY': 'sk2'},
                    'mega2': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:pw2@pg.invalid:5432/mega2'},
                })
            # Directly restore generation via .restore-live.stage (triggers _write_atomic_raw mkstemp ENAMETOOLONG fallback + _replace_path + _unlink_path).
            sm._restore_live_generation(long_root, long_cmp, snap_long)
            self.assertEqual(sm.read_private_bytes(long_root / 'rustfs-init.env'), snap_long[long_root / 'rustfs-init.env'])
            self.assertEqual(sm.read_private_bytes(long_root / 'mega2.env'), snap_long[long_root / 'mega2.env'])

    def test_dl27_r31_effective_dry_run_binds_8mib_limit_and_implicit_yaml_variants(self):
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            docker_cfg_json = tmp / 'docker-cfg.json'
            unfiltered_vols = tmp / 'unfiltered-vols.txt'
            write_psql_stub(bindir / 'psql')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then\n'
                '  case "$*" in\n'
                '    *--filter*) exit 0 ;;\n'
                f'    *) if [ -f "{unfiltered_vols}" ]; then cat "{unfiltered_vols}"; fi; exit 0 ;;\n'
                '  esac\n'
                'fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then\n'
                f'      cat "{docker_cfg_json}"\n'
                '      exit 0\n'
                '    fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}

            # 1. Codex R30 P2-2: _inspect_external_dry_run_storage applies configure_binds(eff_model, values) before ownership/storage checks.
            pop_src_redis = tmp / 'pop-src-redis'
            pop_src_redis.mkdir()
            (pop_src_redis / 'dump.rdb').write_text('rdb', encoding='utf-8')
            empty_override_redis = tmp / 'empty-ovr-redis'
            empty_override_redis.mkdir()
            empty_src_redis = tmp / 'empty-src-redis'
            empty_src_redis.mkdir()
            pop_override_redis = tmp / 'pop-ovr-redis'
            pop_override_redis.mkdir()
            (pop_override_redis / 'dump.rdb').write_text('rdb', encoding='utf-8')

            def bind_model(redis_src):
                return {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24'},
                        'redis': {'image': 'redis:8', 'volumes': [{'type': 'bind', 'source': str(redis_src), 'target': '/data'}]},
                        'rustfs': {'image': 'rustfs:1'},
                        'rustfs-init': {'image': 'rustfs:1'},
                        **upgrade_jobs(),
                        'mega2': {'image': 'mega2:1'},
                    },
                    'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
                }

            src_pop_json = tmp / 'src-pop.json'
            src_pop_json.write_text(json.dumps(bind_model(pop_src_redis)), encoding='utf-8')
            docker_cfg_json.write_text(json.dumps(bind_model(pop_src_redis)), encoding='utf-8')
            with patch.dict(os.environ, env, clear=False):
                with patch('sys.stdout', new_callable=io.StringIO):
                    sm.cli([
                        '--non-interactive', '-p', 'r31bindok', '--deploy-dir', str(dep),
                        '--mode', 'storage-only', '--dry-run',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={src_pop_json}',
                        '--set', f'paths.redis_dir={empty_override_redis}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])
                out_b0, err_b0 = io.StringIO(), io.StringIO()
                rc_b0 = app.cli_main([
                    '--non-interactive', '--mode', 'storage-only', '--dry-run',
                    '--set', 'deployment.project_name=r31bindok',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={src_pop_json}',
                    '--set', f'paths.redis_dir={empty_override_redis}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], environ=env, stdout=out_b0, stderr=err_b0)
                self.assertEqual(rc_b0, 0, err_b0.getvalue())
                sm.cli([
                    '--non-interactive', '-p', 'r31bindok', '--deploy-dir', str(dep),
                    '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={src_pop_json}',
                    '--set', f'paths.redis_dir={empty_override_redis}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ])

                src_empty_json = tmp / 'src-empty.json'
                src_empty_json.write_text(json.dumps(bind_model(empty_src_redis)), encoding='utf-8')
                docker_cfg_json.write_text(json.dumps(bind_model(empty_src_redis)), encoding='utf-8')
                for extra in (['--dry-run'], []):
                    with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                        sm.cli([
                            '--non-interactive', '-p', 'r31bindbad', '--deploy-dir', str(dep),
                            '--mode', 'storage-only', *extra,
                            '--set', 'database.mode=external',
                            '--set', f'compose.file={src_empty_json}',
                            '--set', f'paths.redis_dir={pop_override_redis}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ])
                    out_bb, err_bb = io.StringIO(), io.StringIO()
                    rc_bb = app.cli_main([
                        '--non-interactive', '--mode', 'storage-only', *extra,
                        '--set', 'deployment.project_name=r31bindbad',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={src_empty_json}',
                        '--set', f'paths.redis_dir={pop_override_redis}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ], environ=env, stdout=out_bb, stderr=err_bb)
                    self.assertEqual(rc_bb, 2, extra)
                    self.assertEqual(json.loads(err_bb.getvalue())['error']['code'], 'UNMANAGED_VOLUME')

            # 2. Codex R30 P2-3: serialized Compose JSON payload at exact 8 MiB is allowed, while 8 MiB + 1 refuses UNSAFE_CREDENTIAL_FILE with zero live mutation.
            base_8m_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1', 'labels': {'com.mega2.pad': ''}},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            lim_sec = dep / 'secrets' / 'lim8m'
            with patch.dict(os.environ, env, clear=False):
                sm.cli([
                    '--non-interactive', '-p', 'lim8m', '--deploy-dir', str(dep),
                    '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={src_empty_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ])
                st_lim = sm.cli_state([
                    '--non-interactive', '-p', 'lim8m', '--deploy-dir', str(dep),
                    '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={src_empty_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ])[0]
            env_lim = {'rustfs': sm.read_env(lim_sec / 'rustfs.env'), 'rustfs-init': sm.read_env(lim_sec / 'rustfs-init.env'), 'mega2': sm.read_env(lim_sec / 'mega2.env')}
            sample_stage_txt = json.dumps(sm.render(lim_sec / sm.EXTERNAL_STAGE_DIR, json.loads(json.dumps(base_8m_model)), env_lim, st_lim['values']), ensure_ascii=False, indent=2) + '\n'
            exact_pad_len = (8 * 1048576) - len(sample_stage_txt.encode('utf-8'))
            self.assertGreater(exact_pad_len, 0)
            ok_8m_model = json.loads(json.dumps(base_8m_model))
            ok_8m_model['services']['mega2']['labels']['com.mega2.pad'] = 'a' * exact_pad_len
            ok_8m_txt = json.dumps(sm.render(lim_sec / sm.EXTERNAL_STAGE_DIR, ok_8m_model, env_lim, st_lim['values']), ensure_ascii=False, indent=2) + '\n'
            self.assertEqual(len(ok_8m_txt.encode('utf-8')), 8 * 1048576)
            bad_8m_model = json.loads(json.dumps(base_8m_model))
            bad_8m_model['services']['mega2']['labels']['com.mega2.pad'] = 'a' * (exact_pad_len + 1)
            bad_8m_txt = json.dumps(sm.render(lim_sec / sm.EXTERNAL_STAGE_DIR, bad_8m_model, env_lim, st_lim['values']), ensure_ascii=False, indent=2) + '\n'
            self.assertEqual(len(bad_8m_txt.encode('utf-8')), (8 * 1048576) + 1)

            with patch.dict(os.environ, env, clear=False):
                docker_cfg_json.write_text(json.dumps(ok_8m_model), encoding='utf-8')
                sm.cli([
                    '--non-interactive', '-p', 'lim8m', '--deploy-dir', str(dep),
                    '--mode', 'storage-only',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={src_empty_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ])
                before_8m = _credential_snapshot(lim_sec)
                docker_cfg_json.write_text(json.dumps(bad_8m_model), encoding='utf-8')
                with self.assertRaisesRegex(sm.Refusal, '^UNSAFE_CREDENTIAL_FILE$'):
                    sm.cli([
                        '--non-interactive', '-p', 'lim8m', '--deploy-dir', str(dep),
                        '--mode', 'storage-only',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={src_empty_json}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])
                self.assertEqual(_credential_snapshot(lim_sec), before_8m)

            # 3. Claude R30 P2-1/P2-2/P2-3: single-branch implicit YAML fixtures trigger docker compose fallback cleanly.
            imp_dir = tmp / 'imp-single-branch'
            imp_dir.mkdir()
            imp_bind_dir = imp_dir / 'retained'
            imp_bind_dir.mkdir()
            (imp_bind_dir / 'sentinel').write_text('data', encoding='utf-8')
            yaml_merged_bind = json.dumps(bind_model(imp_bind_dir))
            yaml_named = json.loads(json.dumps(base_storage := {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'}, 'rustfs': {'image': 'rustfs:1'}, 'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1', 'volumes': [{'type': 'volume', 'source': 'customv', 'target': '/var/lib/mega2'}]},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}, 'customv': {'name': 'imp_sb_vol'}},
            }))
            yaml_empty_clean = json.dumps(bind_model(empty_src_redis))
            imp_cases = [
                ('short_bind', 'services:\n  postgres:\n    image: p\n  redis:\n    image: r\n  rustfs:\n    image: rf\n  rustfs-init:\n    image: ri\n  mega2:\n    image: m2\n    volumes:\n      - ./retained:/var/lib/mega2\n', yaml_merged_bind, '', 'UNMANAGED_VOLUME'),
                ('top_block_name', 'services:\n  postgres:\n    image: p\n  redis:\n    image: r\n  rustfs:\n    image: rf\n  rustfs-init:\n    image: ri\n  mega2:\n    image: m2\nvolumes:\n  customv:\n    name: imp_sb_vol\n', json.dumps(yaml_named), 'imp_sb_vol\n', 'UNMANAGED_VOLUME'),
                ('inline_svc_vols', 'services:\n  postgres:\n    image: p\n  redis:\n    image: r\n  rustfs:\n    image: rf\n  rustfs-init:\n    image: ri\n  mega2:\n    image: m2\n    volumes: [./retained:/var/lib/mega2]\n', yaml_merged_bind, '', 'UNMANAGED_VOLUME'),
                ('top_flow_vols', 'services:\n  postgres:\n    image: p\n  redis:\n    image: r\n  rustfs:\n    image: rf\n  rustfs-init:\n    image: ri\n  mega2:\n    image: m2\nvolumes: {customv: {name: imp_sb_vol}}\n', json.dumps(yaml_named), 'imp_sb_vol\n', 'UNMANAGED_VOLUME'),
                ('yaml_merge_alias', 'x-vol: &rv\n  - ./retained:/var/lib/mega2\nservices:\n  postgres:\n    image: p\n  redis:\n    image: r\n  rustfs:\n    image: rf\n  rustfs-init:\n    image: ri\n  mega2:\n    <<: *rv\n    image: m2\n', yaml_merged_bind, '', 'UNMANAGED_VOLUME'),
                ('yaml_merge_list', 'x-vol: &rv\n  - ./retained:/var/lib/mega2\nservices:\n  postgres:\n    image: p\n  redis:\n    image: r\n  rustfs:\n    image: rf\n  rustfs-init:\n    image: ri\n  mega2:\n    <<: [*rv]\n    image: m2\n', yaml_merged_bind, '', 'UNMANAGED_VOLUME'),
                ('extends_yaml', 'services:\n  postgres:\n    image: p\n  redis:\n    image: r\n  rustfs:\n    image: rf\n  rustfs-init:\n    image: ri\n  mega2:\n    extends:\n      file: common.yml\n      service: app\n', yaml_merged_bind, '', 'UNMANAGED_VOLUME'),
                ('block_scalar', 'services:\n  postgres:\n    image: p\n  redis:\n    image: r\n  rustfs:\n    image: rf\n  rustfs-init:\n    image: ri\n  mega2:\n    image: m2\n    volumes:\n      - >-\n', yaml_empty_clean, '', None),
            ]
            imp_tpl_path = imp_dir / 'macos-orbstack-storage-only-compose.yml'
            for cname, ytext, cfg_out, vol_out, exp_code in imp_cases:
                with self.subTest(imp_case=cname):
                    imp_tpl_path.write_text(ytext, encoding='utf-8')
                    docker_cfg_json.write_text(cfg_out, encoding='utf-8')
                    if vol_out:
                        unfiltered_vols.write_text(vol_out, encoding='utf-8')
                    else:
                        unfiltered_vols.unlink(missing_ok=True)
                    prev_c = os.getcwd()
                    try:
                        os.chdir(imp_dir)
                        with patch.dict(os.environ, {**env, 'MEGA2_DEPLOY_DIR': str(imp_dir)}, clear=False):
                            if exp_code is None:
                                with patch('sys.stdout', new_callable=io.StringIO):
                                    sm.cli([
                                        '--non-interactive', '-p', f'imp_{cname}', '--deploy-dir', str(imp_dir),
                                        '--mode', 'storage-only', '--dry-run',
                                        '--set', 'deployment.platform=macos',
                                        '--set', 'database.mode=external',
                                        '--secret-file', f'database.external_mega2_url={app_f}',
                                        '--secret-file', f'database.external_admin_url={adm_f}',
                                    ])
                            else:
                                with self.assertRaisesRegex(sm.Refusal, f'^{exp_code}$'):
                                    sm.cli([
                                        '--non-interactive', '-p', f'imp_{cname}', '--deploy-dir', str(imp_dir),
                                        '--mode', 'storage-only', '--dry-run',
                                        '--set', 'deployment.platform=macos',
                                        '--set', 'database.mode=external',
                                        '--secret-file', f'database.external_mega2_url={app_f}',
                                        '--secret-file', f'database.external_admin_url={adm_f}',
                                    ])
                    finally:
                        os.chdir(prev_c)

    def test_dl27_r32_short_form_json_mounts_dry_run_and_psql_timeout_mapping(self):
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            docker_cfg_json = tmp / 'docker-cfg.json'
            unfiltered_vols = tmp / 'unfiltered-vols.txt'
            write_psql_stub(bindir / 'psql')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then\n'
                '  case "$*" in\n'
                '    *--filter*) exit 0 ;;\n'
                f'    *) if [ -f "{unfiltered_vols}" ]; then cat "{unfiltered_vols}"; fi; exit 0 ;;\n'
                '  esac\n'
                'fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then\n'
                f'      cat "{docker_cfg_json}"\n'
                '      exit 0\n'
                '    fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}

            empty_redis = tmp / 'empty-redis'
            empty_redis.mkdir()
            pop_redis = tmp / 'pop-redis'
            pop_redis.mkdir()
            (pop_redis / 'dump.rdb').write_text('rdb', encoding='utf-8')
            empty_ro = tmp / 'empty-ro'
            empty_ro.mkdir()
            pop_ro = tmp / 'pop-ro'
            pop_ro.mkdir()
            (pop_ro / 'keep.txt').write_text('ro', encoding='utf-8')
            short_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {
                        'image': 'redis:8',
                        'volumes': ['cache:/data', 'extra:/var/cache', f'{empty_ro}:/data/ro-cache:ro'],
                    },
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                },
                'volumes': {'cache': {}, 'extra': {}, 'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            src_short_json = tmp / 'src-short.json'
            src_short_json.write_text(json.dumps(short_model), encoding='utf-8')
            docker_cfg_json.write_text(json.dumps(short_model), encoding='utf-8')

            dry_vals = {
                **cfg,
                'deployment.mode': 'storage-only',
                'deployment.project_name': 'r32short',
                'deployment.deploy_dir': str(dep),
                'database.mode': 'external',
                'compose.file': str(src_short_json),
                'paths.redis_dir': str(empty_redis),
            }
            with patch.dict(os.environ, env, clear=False):
                # Short-form mounts normalize cleanly in _inspect_external_dry_run_storage & CLI --dry-run,
                # normalizing 'cache:/data' for configure_binds while preserving unrelated 'extra:/var/cache'
                # and empty absolute ':ro' bind f'{empty_ro}:/ro-cache:ro'.
                unfiltered_vols.unlink(missing_ok=True)
                write_psql_stub(bindir / 'psql', extra_controls=('engine',))
                self.assertFalse(sm._inspect_external_dry_run_storage(dep / 'secrets' / 'r32short', dry_vals, verified=sm.verify_external(dry_vals)))
                write_psql_stub(bindir / 'psql')
                with patch('sys.stdout', new_callable=io.StringIO):
                    sm.cli([
                        '--non-interactive', '-p', 'r32short', '--deploy-dir', str(dep),
                        '--mode', 'storage-only', '--dry-run',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={src_short_json}',
                        '--set', f'paths.redis_dir={empty_redis}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])
                # Preserved unrelated mount ('extra:/var/cache') is still detected as retained storage.
                unfiltered_vols.write_text('r32short_extra\n', encoding='utf-8')
                with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                    sm.cli([
                        '--non-interactive', '-p', 'r32short', '--deploy-dir', str(dep),
                        '--mode', 'storage-only', '--dry-run',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={src_short_json}',
                        '--set', f'paths.redis_dir={empty_redis}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])
                # Replacement paths.redis_dir directory is inspected and refuses UNMANAGED_VOLUME when populated.
                unfiltered_vols.unlink(missing_ok=True)
                with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                    sm.cli([
                        '--non-interactive', '-p', 'r32short', '--deploy-dir', str(dep),
                        '--mode', 'storage-only', '--dry-run',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={src_short_json}',
                        '--set', f'paths.redis_dir={pop_redis}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ])
                # Anonymous volume ('/anon-data') and populated absolute ':ro' short-form bind both fail
                # UNMANAGED_VOLUME in dry-run and real install.
                anon_model = {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24'},
                        'redis': {'image': 'redis:8', 'volumes': ['cache:/data', '/anon-data']},
                        'rustfs': {'image': 'rustfs:1'},
                        'rustfs-init': {'image': 'rustfs:1'},
                        **upgrade_jobs(),
                        'mega2': {'image': 'mega2:1'},
                    },
                    'volumes': {'cache': {}, 'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
                }
                ro_pop_model = {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24'},
                        'redis': {'image': 'redis:8', 'volumes': ['cache:/data', f'{pop_ro}:/data/ro-cache:ro']},
                        'rustfs': {'image': 'rustfs:1'},
                        'rustfs-init': {'image': 'rustfs:1'},
                        **upgrade_jobs(),
                        'mega2': {'image': 'mega2:1'},
                    },
                    'volumes': {'cache': {}, 'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
                }
                for tag, mdl in (('anon', anon_model), ('ro', ro_pop_model)):
                    src_f = tmp / f'src-{tag}.json'
                    src_f.write_text(json.dumps(mdl), encoding='utf-8')
                    docker_cfg_json.write_text(json.dumps(mdl), encoding='utf-8')
                    for dry_flag in (['--dry-run'], []):
                        with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                            sm.cli([
                                '--non-interactive', '-p', f'r32short_{tag}', '--deploy-dir', str(dep),
                                '--mode', 'storage-only', *dry_flag,
                                '--set', 'database.mode=external',
                                '--set', f'compose.file={src_f}',
                                '--set', f'paths.redis_dir={empty_redis}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                            ])

            # 2. Claude R31 P2-1 / R32 P2-2 + R53 quiet timeout normalization:
            # subprocess.TimeoutExpired in quiet() maps psql -> PROBE_FAILED (and external unreachable),
            # and non-psql subprocesses (e.g. docker) also normalize to Refusal('PROBE_FAILED').
            ve_vals = {
                **cfg,
                'deployment.mode': 'storage-only',
                'deployment.project_name': 'r32timeout',
                'database.mode': 'external',
            }
            for fail_after, exp_code in (
                (0, 'EXTERNAL_PG_ADMIN_UNREACHABLE'),
                (1, 'EXTERNAL_PG_EXPORT_UNREACHABLE'),
                (2, 'EXTERNAL_PG_BUSINESS_UNREACHABLE'),
            ):
                calls = {'n': 0}
                def timeout_run(argv, input='', text=True, capture_output=True, env=None, timeout=15, check=False, _fa=fail_after):
                    idx = calls['n']
                    calls['n'] += 1
                    if idx == _fa:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    db = (env or {}).get('PGDATABASE') or 'postgres'
                    return subprocess.CompletedProcess(argv, 0, json.dumps([{'current_database': db}]) + '\n', '')
                with patch.object(sm.subprocess, 'run', side_effect=timeout_run):
                    with self.assertRaisesRegex(sm.Refusal, f'^{exp_code}$'):
                        sm.verify_external(ve_vals)
                self.assertEqual(calls['n'], fail_after + 1)
            with patch.object(sm.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['docker', 'ps'], 15)):
                with self.assertRaisesRegex(sm.Refusal, '^PROBE_FAILED$'):
                    sm.quiet(['docker', 'ps'])

    def test_dl27_r33_failed_first_website_migration_retry_and_post_init_lock(self):
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            dep = tmp / 'dep'
            dep.mkdir()
            web_created_flag = tmp / 'web_db_created'
            fail_init_flag = tmp / 'fail_website_init'
            fail_init_flag.write_text('1', encoding='utf-8')
            up_calls_log = tmp / 'up_calls.log'

            good_cfg = config()
            node_wrapper = legacy_website_db_init_node_wrapper()
            ext_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                    'megaui-next': {'image': 'megaui:1', 'depends_on': ['website-db-init']},
                    'megaui-collab': {'image': 'collab:1'},
                    'website-db-init': {'image': 'megaui:1', 'command': ['sh', '-ec', node_wrapper]},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            src_json = tmp / 'megaui.json'
            src_json.write_text(json.dumps(ext_model), encoding='utf-8')
            docker_cfg_json = tmp / 'docker-cfg.json'
            docker_cfg_json.write_text(json.dumps(ext_model), encoding='utf-8')

            write_psql_stub(bindir / 'psql', web_created_flag=web_created_flag)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then\n'
                f'      cat "{docker_cfg_json}"\n'
                '      exit 0\n'
                '    fi\n'
                '    if [ "$arg" = "up" ]; then\n'
                f'      echo "up" >> "{up_calls_log}"\n'
                f'      touch "{web_created_flag}"\n'
                f'      if [ -f "{fail_init_flag}" ]; then echo "website-db-init migrate failed" >&2; exit 1; fi\n'
                '      exit 0\n'
                '    fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            sec_dir = tmp / 'inputs'
            sec_dir.mkdir()
            files_map = {k: write_secret(sec_dir / f"{k.split('.', 1)[1]}.dsn", v) for k, v in good_cfg.items()}
            bad_mig_url = 'postgresql://migrate:wrong_initial_pw@pg.invalid/web?sslmode=require&application_name=a%20b'
            files_map['database.external_migrator_url'] = write_secret(sec_dir / 'external_migrator_bad.dsn', bad_mig_url)

            def cli_args(migrator_file, extra=()):
                args = [
                    '--non-interactive', '-p', 'r33initretry', '--deploy-dir', str(dep),
                    '--mode', 'megaui', '--set', 'database.mode=external',
                    '--set', 'database.external_prebuilt=false',
                    '--set', f'compose.file={src_json}',
                    *extra,
                ]
                for opt_k, path in files_map.items():
                    f = migrator_file if opt_k == 'database.external_migrator_url' else path
                    args.extend(['--secret-file', f'{opt_k}={f}'])
                return args

            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}
            root = dep / 'secrets' / 'r33initretry'
            with patch.dict(os.environ, env, clear=False):
                # 1. Initial install: web absent -> website-db-init creates DB, then compose up fails.
                with self.assertRaises(subprocess.CalledProcessError):
                    sm.cli(cli_args(files_map['database.external_migrator_url']))
                self.assertTrue(web_created_flag.is_file())
                self.assertTrue((root / sm.WEBSITE_INIT_PENDING).is_file())
                rustfs_before = (root / 'rustfs.env').read_text(encoding='utf-8')
                collab_before = (root / 'megaui-collab.env').read_text(encoding='utf-8')

                # 2. Retry with corrected migrator password: both --dry-run and real install succeed
                #    without triggering false ROTATION_REQUIRED, while preserving unrelated secrets.
                good_mig_f = write_secret(sec_dir / 'external_migrator_good.dsn', good_cfg['database.external_migrator_url'])
                fail_init_flag.unlink()
                with patch('sys.stdout', new_callable=io.StringIO):
                    sm.cli(cli_args(good_mig_f, ('--dry-run',)))
                self.assertTrue((root / sm.WEBSITE_INIT_PENDING).is_file())

                with patch('sys.stdout', new_callable=io.StringIO):
                    sm.cli(cli_args(good_mig_f))
                self.assertFalse((root / sm.WEBSITE_INIT_PENDING).exists())
                self.assertEqual((root / 'rustfs.env').read_text(encoding='utf-8'), rustfs_before)
                self.assertEqual((root / 'megaui-collab.env').read_text(encoding='utf-8'), collab_before)
                self.assertEqual(
                    sm.read_env(root / 'website-db-init.env')['DATABASE_URL'],
                    good_cfg['database.external_migrator_url'],
                )

                # 3. Once completed & marker cleared, changing migrator password again must refuse ROTATION_REQUIRED.
                other_mig_f = write_secret(
                    sec_dir / 'external_migrator_other.dsn',
                    'postgresql://migrate:second_rotation_pw@pg.invalid/web?sslmode=require&application_name=a%20b',
                )
                with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                    sm.cli(cli_args(other_mig_f))

    def test_dl27_r33_abrupt_crash_around_complete_commit_and_pending_rollback(self):
        for crash_phase in ('before_complete', 'after_complete'):
            with self.subTest(crash_phase=crash_phase), TemporaryDirectory() as temp:
                tmp = Path(temp)
                bindir = tmp / 'bin'
                bindir.mkdir()
                dep = tmp / 'dep'
                dep.mkdir()
                web_created_flag = tmp / 'web_db_created'
                up_calls_log = tmp / 'up_calls.log'

                good_cfg = config()
                node_wrapper = legacy_website_db_init_node_wrapper()
                ext_model = {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24'},
                        'redis': {'image': 'redis:8'},
                        'rustfs': {'image': 'rustfs:1'},
                        'rustfs-init': {'image': 'rustfs:1'},
                        **upgrade_jobs(),
                        'mega2': {'image': 'mega2:1'},
                        'megaui-next': {'image': 'megaui:1', 'depends_on': ['website-db-init']},
                        'megaui-collab': {'image': 'collab:1'},
                        'website-db-init': {'image': 'megaui:1', 'command': ['sh', '-ec', node_wrapper]},
                    },
                    'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
                }
                src_json = tmp / 'megaui.json'
                src_json.write_text(json.dumps(ext_model), encoding='utf-8')
                docker_cfg_json = tmp / 'docker-cfg.json'
                docker_cfg_json.write_text(json.dumps(ext_model), encoding='utf-8')

                write_psql_stub(bindir / 'psql', web_created_flag=web_created_flag)
                (bindir / 'docker').write_text(
                    '#!/bin/sh\n'
                    'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                    'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                    '  for arg in "$@"; do\n'
                    '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                    '    if [ "$arg" = "--format" ]; then\n'
                    f'      cat "{docker_cfg_json}"\n'
                    '      exit 0\n'
                    '    fi\n'
                    '    if [ "$arg" = "up" ]; then\n'
                    f'      echo "up" >> "{up_calls_log}"\n'
                    f'      touch "{web_created_flag}"\n'
                    '      exit 0\n'
                    '    fi\n'
                    '  done\n'
                    '  exit 0\n'
                    'fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (bindir / 'docker').chmod(0o755)

                sec_dir = tmp / 'inputs'
                sec_dir.mkdir()
                files_map = {k: write_secret(sec_dir / f"{k.split('.', 1)[1]}.dsn", v) for k, v in good_cfg.items()}
                bad_mig_url = 'postgresql://migrate:wrong_initial_pw@pg.invalid/web?sslmode=require&application_name=a%20b'
                files_map['database.external_migrator_url'] = write_secret(sec_dir / 'external_migrator_bad.dsn', bad_mig_url)
                good_mig_f = write_secret(sec_dir / 'external_migrator_good.dsn', good_cfg['database.external_migrator_url'])

                def cli_args(migrator_file, extra=()):
                    args = [
                        '--non-interactive', '-p', 'r33crash', '--deploy-dir', str(dep),
                        '--mode', 'megaui', '--set', 'database.mode=external',
                        '--set', 'database.external_prebuilt=false',
                        '--set', f'compose.file={src_json}',
                        *extra,
                    ]
                    for opt_k, path in files_map.items():
                        f = migrator_file if opt_k == 'database.external_migrator_url' else path
                        args.extend(['--secret-file', f'{opt_k}={f}'])
                    return args

                env = {
                    'PATH': f'{bindir}:/bin:/usr/bin',
                    'HOME': str(tmp),
                    'TMPDIR': str(tmp),
                    'MEGA2_DEPLOY_DIR': str(dep),
                    'PYTHONDONTWRITEBYTECODE': '1',
                }
                root = dep / 'secrets' / 'r33crash'
                child_code = (
                    'import json, os, sys\n'
                    'from pathlib import Path\n'
                    f'sys.path.insert(0, {str(STAGE / "scripts")!r})\n'
                    'from deploy_local.py import secrets_mgr as sm\n'
                    f'gen_target = Path({str(root / sm.GENERATION_FILE)!r})\n'
                    f'phase = {crash_phase!r}\n'
                    'real_aw = sm.atomic_write\n'
                    'def crash_aw(path, content, *args, **kwargs):\n'
                    '    p = Path(path)\n'
                    '    is_commit = p == gen_target and isinstance(content, str) and \'"complete": true\' in content\n'
                    '    if is_commit and phase == "before_complete":\n'
                    '        os._exit(99)\n'
                    '    res = real_aw(path, content, *args, **kwargs)\n'
                    '    if is_commit and phase == "after_complete":\n'
                    '        os._exit(99)\n'
                    '    return res\n'
                    'sm.atomic_write = crash_aw\n'
                    f'sm.cli({cli_args(files_map["database.external_migrator_url"])!r})\n'
                )
                proc = subprocess.run([sys.executable, '-I', '-B', '-c', child_code], env=env, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 99, proc.stderr)
                self.assertFalse(up_calls_log.exists())
                self.assertFalse(web_created_flag.exists())
                self.assertTrue((root / sm.WEBSITE_INIT_PENDING).is_file())
                self.assertTrue((root / sm.PUBLISH_TX).is_file())
                gen_doc = sm._read_generation(root)
                if crash_phase == 'before_complete':
                    self.assertFalse(gen_doc.get('complete'))
                else:
                    self.assertTrue(gen_doc.get('complete'))

                with patch.dict(os.environ, env, clear=False):
                    if crash_phase == 'after_complete':
                        with patch('sys.stdout', new_callable=io.StringIO):
                            sm.cli(cli_args(good_mig_f, ('--dry-run',)))
                        self.assertTrue((root / sm.WEBSITE_INIT_PENDING).is_file())
                    with patch('sys.stdout', new_callable=io.StringIO):
                        sm.cli(cli_args(good_mig_f))

                self.assertFalse((root / sm.WEBSITE_INIT_PENDING).exists())
                self.assertFalse((root / sm.PUBLISH_TX).exists())
                self.assertFalse((root / sm.FIRST_PUBLISH_TX).exists())
                self.assertTrue(sm._read_generation(root).get('complete'))
                self.assertEqual(
                    sm.read_env(root / 'website-db-init.env')['DATABASE_URL'],
                    good_cfg['database.external_migrator_url'],
                )
                self.assertEqual(up_calls_log.read_text(encoding='utf-8').splitlines(), ['up'])

                # Reinstall with pre-existing pending record interrupted before complete=true restores prior pending bytes.
                prior_pending_bytes = json.dumps({
                    'version': 1,
                    'mode': 'megaui',
                    'prebuilt': False,
                    'business_megaui': ['web', 'web'],
                    'migrator_role': 'prior_migrate',
                    'admin_role': 'init',
                    'cluster': ['pg.invalid', 5432],
                }, sort_keys=True).encode('utf-8')
                sm.atomic_write(root / sm.WEBSITE_INIT_PENDING, prior_pending_bytes)
                web_created_flag.unlink()
                reinstall_child = (
                    'import os, sys\n'
                    'from pathlib import Path\n'
                    f'sys.path.insert(0, {str(STAGE / "scripts")!r})\n'
                    'from deploy_local.py import secrets_mgr as sm\n'
                    f'gen_target = Path({str(root / sm.GENERATION_FILE)!r})\n'
                    'real_aw = sm.atomic_write\n'
                    'def crash_before_commit(path, content, *args, **kwargs):\n'
                    '    if Path(path) == gen_target and isinstance(content, str) and \'"complete": true\' in content:\n'
                    '        os._exit(99)\n'
                    '    return real_aw(path, content, *args, **kwargs)\n'
                    'sm.atomic_write = crash_before_commit\n'
                    f'sm.cli({cli_args(good_mig_f)!r})\n'
                )
                proc2 = subprocess.run([sys.executable, '-I', '-B', '-c', reinstall_child], env=env, capture_output=True, text=True)
                self.assertEqual(proc2.returncode, 99, proc2.stderr)
                self.assertNotEqual((root / sm.WEBSITE_INIT_PENDING).read_bytes(), prior_pending_bytes)
                sm._reconcile_interrupted_publication(root, root / 'deploy-local.compose.yml')
                self.assertEqual((root / sm.WEBSITE_INIT_PENDING).read_bytes(), prior_pending_bytes)
                self.assertFalse((root / sm.PUBLISH_TX).exists())
                self.assertTrue(sm._read_generation(root).get('complete'))

    def test_dl27_r33_dry_run_vs_install_website_db_init_command_parity(self):
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            dep = tmp / 'dep'
            dep.mkdir()

            cfg = config()
            bad_cmd_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                    'megaui-next': {'image': 'megaui:1', 'depends_on': ['website-db-init']},
                    'megaui-collab': {'image': 'collab:1'},
                    'website-db-init': {'image': 'megaui:1', 'command': ['/bin/sh', '-ec', 'exec /app/init-db']},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            src_json = tmp / 'bad-init.json'
            src_json.write_text(json.dumps(bad_cmd_model), encoding='utf-8')
            docker_cfg_json = tmp / 'docker-cfg.json'
            docker_cfg_json.write_text(json.dumps(bad_cmd_model), encoding='utf-8')

            write_psql_stub(bindir / 'psql')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then\n'
                f'      cat "{docker_cfg_json}"\n'
                '      exit 0\n'
                '    fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            sec_dir = tmp / 'inputs'
            sec_dir.mkdir()
            secret_flags = []
            for opt_k, val in cfg.items():
                f = write_secret(sec_dir / f"{opt_k.split('.', 1)[1]}.dsn", val)
                secret_flags.extend(['--secret-file', f'{opt_k}={f}'])

            base_flags = [
                '--non-interactive', '--mode', 'megaui',
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=false',
                '--set', f'compose.file={src_json}',
                *secret_flags,
            ]
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}

            # Standalone secrets_mgr.py --dry-run, top-level app.py --dry-run, and real install all refuse INVALID_WEBSITE_DB_INIT_COMMAND.
            sm_dry = subprocess.run(
                [sys.executable, '-I', '-B', str(SECRETS_MGR_PY), '-p', 'r33cmd', '--deploy-dir', str(dep), '--dry-run', *base_flags],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(sm_dry.returncode, 0)
            self.assertIn('INVALID_WEBSITE_DB_INIT_COMMAND', sm_dry.stderr)

            with patch.dict(os.environ, env, clear=False):
                for dry_flag in (['--dry-run'], []):
                    with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO) as err_io:
                        rc = app.cli_main(['--set', 'deployment.project_name=r33cmd', '--set', f'deployment.deploy_dir={dep}', *dry_flag, *base_flags])
                    self.assertEqual(rc, 2)
                    self.assertEqual(json.loads(err_io.getvalue())['error']['code'], 'INVALID_WEBSITE_DB_INIT_COMMAND')
                with self.assertRaisesRegex(sm.Refusal, '^INVALID_WEBSITE_DB_INIT_COMMAND$'):
                    sm.cli(['-p', 'r33cmd', '--deploy-dir', str(dep), *base_flags])

    def test_dl27_r36_install_holds_lock_through_persist_and_serializes_writers(self):
        # Codex P1 & Claude P2-2: install_external_from_state holds install.lock through
        # _persist_external_topology_state and serializes concurrent writers via install.lock.
        import fcntl
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            dep = tmp / 'deploy'
            bindir = tmp / 'bin'
            bindir.mkdir()
            megaui_model = {
                'services': {
                    'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'local_pg_password'}},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'depends_on': {'postgres': {}, 'redis': {}},
                        'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:local_pg_password@postgres:5432/mega2'},
                    },
                    'megaui-next': {
                        'image': 'megaui:1',
                        'depends_on': {'website-db-init': {'condition': 'service_completed_successfully'}},
                        'environment': {'DATABASE_URL': 'postgres://megaui:local_pg_password@postgres:5432/website'},
                    },
                    'megaui-collab': {
                        'image': 'megaui-collab:1',
                    },
                    'website-db-init': {
                        'image': 'node:20',
                        'command': ['sh', '-ec', legacy_website_db_init_node_wrapper()],
                        'depends_on': {'postgres': {'condition': 'service_healthy'}},
                        'environment': {'DATABASE_URL': 'postgres://migrator:local_pg_password@postgres:5432/website'},
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
            }
            (tmp / 'megaui.json').write_text(json.dumps(megaui_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--format" ]; then cat "' + str(tmp / 'megaui.json') + '"; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            app_f = write_secret(tmp / 'app.dsn', url('app', 'a'))
            adm_f = write_secret(tmp / 'adm.dsn', url('control', 'postgres'))
            web_f = write_secret(tmp / 'web.dsn', url('web', 'web'))
            mig_f = write_secret(tmp / 'mig.dsn', url('migrate', 'web'))
            init_f = write_secret(tmp / 'init.dsn', url('init', 'postgres'))
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(dep),
            }
            ops_a = [
                ('cli_flag', ('deployment.non_interactive', True)),
                ('cli_flag', ('deployment.mode', 'megaui')),
                ('set', 'deployment.project_name=lockproj'),
                ('set', f'deployment.deploy_dir={dep}'),
                ('set', 'database.mode=external'),
                ('set', 'database.external_prebuilt=false'),
                ('set', f'compose.file={tmp / "megaui.json"}'),
                ('secret-file', f'database.external_mega2_url={app_f}'),
                ('secret-file', f'database.external_admin_url={adm_f}'),
                ('secret-file', f'database.external_megaui_url={web_f}'),
                ('secret-file', f'database.external_migrator_url={mig_f}'),
                ('secret-file', f'database.external_db_init_admin_url={init_f}'),
            ]
            ops_b = list(ops_a)
            ops_b[5] = ('set', 'database.external_prebuilt=true')

            st_a = config_loader.load_state(environ=env, cli_ops=ops_a)
            st_b = config_loader.load_state(environ=env, cli_ops=ops_b)
            lock_path = dep / 'secrets' / 'lockproj' / 'install.lock'
            real_persist = sm._persist_external_topology_state
            lock_observed = []
            concurrent_refused = []

            def spy_persist(*args, **kwargs):
                fd = os.open(str(lock_path), os.O_RDONLY)
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        lock_observed.append(False)
                    except BlockingIOError:
                        lock_observed.append(True)
                finally:
                    os.close(fd)
                res = real_persist(*args, **kwargs)
                # While install.lock is still held by A, a concurrent install B is rejected before mutation.
                if not concurrent_refused:
                    try:
                        sm.install_external_from_state(st_b, environ=env)
                    except BlockingIOError:
                        concurrent_refused.append(True)
                return res

            with patch.dict(os.environ, env, clear=False), \
                    patch.object(sm, '_persist_external_topology_state', side_effect=spy_persist):
                sm.install_external_from_state(st_a, environ=env)
            self.assertEqual(lock_observed, [True])
            self.assertEqual(concurrent_refused, [True])
            gen_a = sm._read_generation(dep / 'secrets' / 'lockproj')
            self.assertFalse(gen_a.get('prebuilt'))
            state_path = dep / 'deploy-state.json'
            self.assertFalse(json.loads(state_path.read_text(encoding='utf-8'))['values'].get('database.external_prebuilt'))

            # Once A releases install.lock, sequential install B serializes cleanly and updates deploy-state.json.
            with patch.dict(os.environ, env, clear=False):
                sm.install_external_from_state(st_b, environ=env)
            self.assertIs(json.loads(state_path.read_text(encoding='utf-8'))['values']['database.external_prebuilt'], True)
            self.assertIs(sm._read_generation(dep / 'secrets' / 'lockproj').get('prebuilt'), True)

    def test_dl27_r36_rotate_and_wal_resume_preserve_database_mode_and_prebuilt(self):
        # Codex P2: rotate() and WAL resume preserve database_mode='external' and prebuilt=True in .generation.json,
        # allowing clean transition afterward to prebuilt=False.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            dep = tmp / 'deploy'
            root = dep / 'secrets' / 'rotpreb'
            bindir = tmp / 'bin'
            bindir.mkdir()
            megaui_model = {
                'services': {
                    'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'local_pg_password'}},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'depends_on': {'postgres': {}, 'redis': {}},
                        'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:local_pg_password@postgres:5432/mega2'},
                    },
                    'megaui-next': {
                        'image': 'megaui:1',
                        'depends_on': {'website-db-init': {'condition': 'service_completed_successfully'}},
                        'environment': {'DATABASE_URL': 'postgres://megaui:local_pg_password@postgres:5432/website'},
                    },
                    'megaui-collab': {
                        'image': 'megaui-collab:1',
                    },
                    'website-db-init': {
                        'image': 'node:20',
                        'command': ['sh', '-ec', legacy_website_db_init_node_wrapper()],
                        'depends_on': {'postgres': {'condition': 'service_healthy'}},
                        'environment': {'DATABASE_URL': 'postgres://migrator:local_pg_password@postgres:5432/website'},
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
            }
            compose_f = tmp / 'megaui.json'
            compose_f.write_text(json.dumps(megaui_model), encoding='utf-8')
            pw_state = {'app': 'p%@$'}
            fail_alter = tmp / 'fail_alter'
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--format" ]; then cat "' + str(compose_f) + '"; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            write_psql_stub(bindir / 'psql', rotation_auth=True)

            real_quiet = sm.quiet
            fake_cat = _Dl27Catalog(include_engine_on_megaui=False)

            def fake_quiet(command, payload='', env=None):
                if not command or command[0] != 'psql':
                    return real_quiet(command, payload, env)
                pw = (env or {}).get('PGPASSWORD', '')
                dsn = command[-1] if command else ''
                user = (env or {}).get('PGUSER') or (sm.urlsplit(dsn).username if '://' in dsn else '') or ''
                db = (env or {}).get('PGDATABASE') or (sm.urlsplit(dsn).path.lstrip('/') if '://' in dsn else '') or ''
                sql = (payload or '').strip()
                if sql.startswith('ALTER ROLE "app" PASSWORD '):
                    pending = json.loads((root / sm.WAL).read_text())['pending_new_secret']
                    pw_state['app'] = pending
                    if fail_alter.exists():
                        raise InterruptedError('crash after ALTER ROLE')
                    return ''
                if user == 'control':
                    if pw != 'p%@$':
                        raise sm.Refusal('AUTH_REJECTED')
                elif user == 'app':
                    if pw != pw_state['app']:
                        raise sm.Refusal('AUTH_REJECTED')
                if 'datname = ANY' in sql:
                    return json.dumps([{'datname': 'web'}]) + '\n'
                if 'rolsuper' in sql and 'pg_catalog.pg_roles' not in sql:
                    return json.dumps([{'is_super': True, 'is_bypass': True}]) + '\n'
                if any(k in sql for k in ('__dl85_batch__', 'LOCK TABLE', 'pg_prepared_xacts', 'server_version_num', 'has_database_privilege', 'has_sequence_privilege', 'SELECT current_database()', 'json_agg')):
                    return _quiet_psql_catalog(fake_cat, payload, env)
                return f'{user or "app"}\n'

            app_f = write_secret(tmp / 'app.dsn', url('app', 'a'))
            adm_f = write_secret(tmp / 'adm.dsn', url('control', 'postgres'))
            web_f = write_secret(tmp / 'web.dsn', url('web', 'web'))
            mig_f = write_secret(tmp / 'mig.dsn', url('migrate', 'web'))
            init_f = write_secret(tmp / 'init.dsn', url('init', 'postgres'))
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(dep),
            }
            base_preb_args = [
                '--non-interactive', '-p', 'rotpreb', '--mode', 'megaui',
                '--deploy-dir', str(dep),
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=true',
                '--set', f'compose.file={compose_f}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
                '--secret-file', f'database.external_megaui_url={web_f}',
            ]
            with patch.dict(os.environ, env, clear=False), patch.object(sm, 'quiet', side_effect=fake_quiet):
                sm.cli(base_preb_args)
                gen0 = sm._read_generation(root)
                self.assertEqual(gen0['database_mode'], 'external')
                self.assertIs(gen0['prebuilt'], True)
                self.assertFalse((root / 'website-db-init.env').exists())

                # 1. Clean rotate() keeps database_mode='external' and prebuilt=True.
                rot_args = [
                    '--non-interactive', '-p', 'rotpreb', '--mode', 'megaui',
                    '--deploy-dir', str(dep),
                    '--set', 'database.mode=external',
                    '--set', 'database.external_prebuilt=true',
                    '--set', f'compose.file={compose_f}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--regenerate-secrets',
                ]
                sm.cli(rot_args)
                gen1 = sm._read_generation(root)
                self.assertEqual(gen1['database_mode'], 'external')
                self.assertIs(gen1['prebuilt'], True)
                self.assertFalse((root / 'website-db-init.env').exists())

                # 2. Interrupted rotate() + WAL resume keeps database_mode='external' and prebuilt=True.
                from urllib.parse import quote
                write_secret(app_f, f'postgresql://app:{quote(pw_state["app"], safe="")}@pg.invalid/a?sslmode=require&application_name=a%20b')
                fail_alter.write_text('1', encoding='utf-8')
                with self.assertRaises(InterruptedError):
                    sm.cli(rot_args)
                self.assertTrue((root / sm.WAL).exists())
                fail_alter.unlink()
                sm.cli(['--non-interactive', '-p', 'rotpreb', '--mode', 'megaui', '--deploy-dir', str(dep), '--set', f'compose.file={compose_f}'])
                self.assertFalse((root / sm.WAL).exists())
                gen2 = sm._read_generation(root)
                self.assertEqual(gen2['database_mode'], 'external')
                self.assertIs(gen2['prebuilt'], True)

                # 3. Transitioning to prebuilt=False afterward succeeds cleanly without false UNMANAGED_VOLUME.
                write_secret(app_f, f'postgresql://app:{quote(pw_state["app"], safe="")}@pg.invalid/a?sslmode=require&application_name=a%20b')
                sm.cli([
                    '--non-interactive', '-p', 'rotpreb', '--mode', 'megaui',
                    '--deploy-dir', str(dep),
                    '--set', 'database.mode=external',
                    '--set', 'database.external_prebuilt=false',
                    '--set', f'compose.file={compose_f}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--secret-file', f'database.external_megaui_url={web_f}',
                    '--secret-file', f'database.external_migrator_url={mig_f}',
                    '--secret-file', f'database.external_db_init_admin_url={init_f}',
                ])
                gen3 = sm._read_generation(root)
                self.assertEqual(gen3['database_mode'], 'external')
                self.assertFalse(gen3.get('prebuilt'))
                self.assertTrue((root / 'website-db-init.env').is_file())

    def test_dl27_r36_publish_tx_committed_vs_unresolved_dry_run_parity(self):
        # Claude P2-1: production-written committed PUBLISH_TX passes dry-run without mutation and matches
        # real install, unresolved PUBLISH_TX refuses UNMANAGED_VOLUME in dry-run (while real install
        # reconciles), and malformed PUBLISH_TX refuses INVALID_PUBLISH_RECORD.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            dep = tmp / 'deploy'
            sec_root = dep / 'secrets' / 'pubtx'
            bindir = tmp / 'bin'
            bindir.mkdir()
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'local_pg_password'}},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'depends_on': {'postgres': {}, 'redis': {}},
                        'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:local_pg_password@postgres:5432/mega2'},
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
            }
            compose_f = tmp / 'storage.json'
            compose_f.write_text(json.dumps(storage_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--format" ]; then cat "' + str(compose_f) + '"; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            app_f = write_secret(tmp / 'app.dsn', url('app', 'a'))
            adm_f = write_secret(tmp / 'adm.dsn', url('control', 'postgres'))
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(dep),
            }
            cli_flags = [
                '--non-interactive', '--mode', 'storage-only',
                '--set', 'deployment.project_name=pubtx',
                '--set', 'database.mode=external',
                '--set', f'compose.file={compose_f}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            # (0) Claude P2-1: first-install hard-kill cases on fresh roots (before and after publish(mark_complete=False)).
            # Here _validate_publish_tx_read_only is the unique guard refusing UNMANAGED_VOLUME on --dry-run.
            for crash_point in ('before_publish', 'after_publish'):
                with self.subTest(first_install_crash=crash_point):
                    dep_first = tmp / f'deploy_first_{crash_point}'
                    sec_first = dep_first / 'secrets' / 'pubtxfirst'
                    live_first = sec_first / 'deploy-local.compose.yml'
                    env_first = dict(env, MEGA2_DEPLOY_DIR=str(dep_first))
                    flags_first = [
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=pubtxfirst',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={compose_f}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ]
                    ops_first_json = json.dumps([
                        ['cli_flag', ['deployment.non_interactive', True]],
                        ['cli_flag', ['deployment.mode', 'storage-only']],
                        ['set', 'deployment.project_name=pubtxfirst'],
                        ['set', 'database.mode=external'],
                        ['set', f'compose.file={compose_f}'],
                        ['secret-file', f'database.external_mega2_url={app_f}'],
                        ['secret-file', f'database.external_admin_url={adm_f}'],
                    ])
                    if crash_point == 'before_publish':
                        crash_script = (
                            'import json, os, sys\n'
                            'from unittest.mock import patch\n'
                            'sys.path.insert(0, sys.argv[1])\n'
                            'from deploy_local.py import config_loader, secrets_mgr as sm\n'
                            'st = config_loader.load_state(environ=os.environ, cli_ops=json.loads(sys.argv[2]))\n'
                            'real_pub = sm.publish\n'
                            'def crash_pub(root, env_map, **kw):\n'
                            '    if kw.get("mark_complete") is False:\n'
                            '        os._exit(9)\n'
                            '    return real_pub(root, env_map, **kw)\n'
                            'with patch.object(sm, "publish", side_effect=crash_pub):\n'
                            '    sm.install_external_from_state(st)\n'
                        )
                    else:
                        crash_script = (
                            'import json, os, sys\n'
                            'from pathlib import Path\n'
                            'from unittest.mock import patch\n'
                            'sys.path.insert(0, sys.argv[1])\n'
                            'from deploy_local.py import config_loader, secrets_mgr as sm\n'
                            'live_compose = Path(sys.argv[2])\n'
                            'st = config_loader.load_state(environ=os.environ, cli_ops=json.loads(sys.argv[3]))\n'
                            'real_aw = sm.atomic_write\n'
                            'def crash_aw(path, text):\n'
                            '    if Path(path) == live_compose:\n'
                            '        os._exit(9)\n'
                            '    return real_aw(path, text)\n'
                            'with patch.object(sm, "atomic_write", side_effect=crash_aw):\n'
                            '    sm.install_external_from_state(st)\n'
                        )
                    cmd_tail = (
                        ['-I', '-B', '-c', crash_script, str(STAGE / 'scripts'), ops_first_json]
                        if crash_point == 'before_publish'
                        else ['-I', '-B', '-c', crash_script, str(STAGE / 'scripts'), str(live_first), ops_first_json]
                    )
                    p_first = subprocess.run([sys.executable, *cmd_tail], env=env_first, capture_output=True, text=True, check=False)
                    self.assertEqual(p_first.returncode, 9, p_first.stderr)
                    self.assertTrue((sec_first / sm.PUBLISH_TX).is_file())
                    if crash_point == 'before_publish':
                        self.assertFalse((sec_first / sm.GENERATION_FILE).exists())
                    else:
                        self.assertIs(sm._read_generation(sec_first).get('complete'), False)
                    first_tx_bytes = (sec_first / sm.PUBLISH_TX).read_bytes()
                    with patch.dict(os.environ, env_first, clear=False):
                        with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                            sm.cli([
                                '-p', 'pubtxfirst', '--deploy-dir', str(dep_first), '--mode', 'storage-only',
                                '--non-interactive', '--dry-run', '--set', 'database.mode=external',
                                '--set', f'compose.file={compose_f}',
                                '--secret-file', f'database.external_mega2_url={app_f}',
                                '--secret-file', f'database.external_admin_url={adm_f}',
                            ])
                        out_f, err_f = io.StringIO(), io.StringIO()
                        self.assertEqual(app.cli_main([*flags_first, '--dry-run'], environ=env_first, stdout=out_f, stderr=err_f), 2)
                        self.assertEqual(json.loads(err_f.getvalue())['error']['code'], 'UNMANAGED_VOLUME')
                        self.assertEqual((sec_first / sm.PUBLISH_TX).read_bytes(), first_tx_bytes)
                        with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO) as err_rec:
                            self.assertEqual(app.cli_main(flags_first, environ=env_first, stderr=err_rec), 0, err_rec.getvalue())
                    self.assertFalse((sec_first / sm.PUBLISH_TX).exists())
                    self.assertIs(sm._read_generation(sec_first).get('complete'), True)

            with patch.dict(os.environ, env, clear=False):
                with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO):
                    self.assertEqual(app.cli_main(cli_flags, environ=env), 0)

            cli_ops_json = json.dumps([
                ['cli_flag', ['deployment.non_interactive', True]],
                ['cli_flag', ['deployment.mode', 'storage-only']],
                ['set', 'deployment.project_name=pubtx'],
                ['set', 'database.mode=external'],
                ['set', f'compose.file={compose_f}'],
                ['secret-file', f'database.external_mega2_url={app_f}'],
                ['secret-file', f'database.external_admin_url={adm_f}'],
            ])

            # (i) Crash inside _cleanup_committed_publication leaves a real production-written committed PUBLISH_TX.
            crash_committed = (
                'import json, os, sys\n'
                'from unittest.mock import patch\n'
                'sys.path.insert(0, sys.argv[1])\n'
                'from deploy_local.py import config_loader, secrets_mgr as sm\n'
                'st = config_loader.load_state(environ=os.environ, cli_ops=json.loads(sys.argv[2]))\n'
                'with patch.object(sm, "_cleanup_committed_publication", side_effect=lambda *a, **kw: os._exit(9)):\n'
                '    sm.install_external_from_state(st)\n'
            )
            p_comm = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_committed, str(STAGE / 'scripts'), cli_ops_json],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_comm.returncode, 9, p_comm.stderr)
            self.assertTrue((sec_root / sm.PUBLISH_TX).is_file())
            self.assertIs(sm._read_generation(sec_root).get('complete'), True)
            snap_committed = {p.name: p.read_bytes() for p in sec_root.iterdir() if p.is_file() and p.name != 'install.lock'}

            with patch.dict(os.environ, env, clear=False):
                with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO):
                    self.assertEqual(app.cli_main([*cli_flags, '--dry-run'], environ=env), 0)
                with patch('sys.stdout', new_callable=io.StringIO):
                    sm.cli(['-p', 'pubtx', '--deploy-dir', str(dep), '--mode', 'storage-only', '--non-interactive', '--dry-run',
                            '--set', 'database.mode=external', '--set', f'compose.file={compose_f}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}'])
            pub_dry = subprocess.run(
                [str(SCRIPT), *cli_flags, '--dry-run'],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(pub_dry.returncode, 0, pub_dry.stderr)
            self.assertEqual({p.name: p.read_bytes() for p in sec_root.iterdir() if p.is_file() and p.name != 'install.lock'}, snap_committed)
            with patch.dict(os.environ, env, clear=False):
                with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO):
                    self.assertEqual(app.cli_main(cli_flags, environ=env), 0)
            self.assertFalse((sec_root / sm.PUBLISH_TX).exists())

            # (ii) Crash before live_compose atomic_write leaves a real production-written unresolved PUBLISH_TX.
            live_compose = sec_root / 'deploy-local.compose.yml'
            crash_unresolved = (
                'import json, os, sys\n'
                'from pathlib import Path\n'
                'from unittest.mock import patch\n'
                'sys.path.insert(0, sys.argv[1])\n'
                'from deploy_local.py import config_loader, secrets_mgr as sm\n'
                'live_compose = Path(sys.argv[2])\n'
                'st = config_loader.load_state(environ=os.environ, cli_ops=json.loads(sys.argv[3]))\n'
                'real_aw = sm.atomic_write\n'
                'def crash_at_compose(path, text):\n'
                '    if Path(path) == live_compose:\n'
                '        os._exit(9)\n'
                '    return real_aw(path, text)\n'
                'with patch.object(sm, "atomic_write", side_effect=crash_at_compose):\n'
                '    sm.install_external_from_state(st)\n'
            )
            p_unres = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_unresolved, str(STAGE / 'scripts'), str(live_compose), cli_ops_json],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_unres.returncode, 9, p_unres.stderr)
            self.assertTrue((sec_root / sm.PUBLISH_TX).is_file())
            self.assertIs(sm._read_generation(sec_root).get('complete'), False)
            tx_bytes = (sec_root / sm.PUBLISH_TX).read_bytes()

            with patch.dict(os.environ, env, clear=False):
                with self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                    sm.cli(['-p', 'pubtx', '--deploy-dir', str(dep), '--mode', 'storage-only', '--non-interactive', '--dry-run',
                            '--set', 'database.mode=external', '--set', f'compose.file={compose_f}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}'])
                out_u, err_u = io.StringIO(), io.StringIO()
                self.assertEqual(app.cli_main([*cli_flags, '--dry-run'], environ=env, stdout=out_u, stderr=err_u), 2)
                self.assertEqual(json.loads(err_u.getvalue())['error']['code'], 'UNMANAGED_VOLUME')
                self.assertEqual((sec_root / sm.PUBLISH_TX).read_bytes(), tx_bytes)
                # Real install reconciles unresolved PUBLISH_TX cleanly.
                with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO):
                    self.assertEqual(app.cli_main(cli_flags, environ=env), 0)
            self.assertFalse((sec_root / sm.PUBLISH_TX).exists())

            # (iii) Partially cleaned legitimate committed PUBLISH_TX (whole snap dir gone, single snap file
            # unlinked, or empty snap dir) still passes --dry-run without mutation and reconciles on real install.
            for cleanup_case in ('remove_dir', 'unlink_one', 'empty_dir'):
                with self.subTest(committed_snap_cleanup=cleanup_case):
                    p_comm2 = subprocess.run(
                        [sys.executable, '-I', '-B', '-c', crash_committed, str(STAGE / 'scripts'), cli_ops_json],
                        env=env, capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(p_comm2.returncode, 9, p_comm2.stderr)
                    (sec_root / sm.PUBLISH_COMPOSE_SNAP).unlink(missing_ok=True)
                    snap_dir = sec_root / sm.PUBLISH_SNAP_DIR
                    if cleanup_case == 'remove_dir':
                        sm._remove_publish_snaps(sec_root)
                    elif cleanup_case == 'unlink_one':
                        snap_files = sorted(snap_dir.iterdir())
                        self.assertGreater(len(snap_files), 1)
                        snap_files[0].unlink()
                    else:
                        for sf in list(snap_dir.iterdir()):
                            sf.unlink()
                    self.assertTrue((sec_root / sm.PUBLISH_TX).is_file())
                    snap_partial_clean = {p.name: p.read_bytes() for p in sec_root.iterdir() if p.is_file() and p.name != 'install.lock'}
                    with patch.dict(os.environ, env, clear=False):
                        sm._validate_publish_tx_read_only(sec_root, live_compose)
                        with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO):
                            self.assertEqual(app.cli_main([*cli_flags, '--dry-run'], environ=env), 0)
                        self.assertEqual({p.name: p.read_bytes() for p in sec_root.iterdir() if p.is_file() and p.name != 'install.lock'}, snap_partial_clean)
                        with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO):
                            self.assertEqual(app.cli_main(cli_flags, environ=env), 0)
                    self.assertFalse((sec_root / sm.PUBLISH_TX).exists())

            # (iv) Malformed PUBLISH_TX (including empty sha256 and boolean bytes shapes)
            # continues to fail closed with INVALID_PUBLISH_RECORD.
            for bad_tx_name, bad_tx_payload in (
                ('empty_dict', '{}'),
                ('list_digests', json.dumps({
                    'version': 1,
                    'kind': 'reinstall',
                    'compose_path': str(live_compose),
                    'compose_present': True,
                    'file_digests': [],
                })),
                ('reinstall_empty_digests', json.dumps({
                    'version': 1,
                    'kind': 'reinstall',
                    'compose_path': str(live_compose),
                    'compose_present': True,
                    'compose_sha256': '0' * 64,
                    'compose_bytes': 1,
                    'file_digests': {},
                })),
                ('file_empty_sha256', json.dumps({
                    'version': 1,
                    'kind': 'first-install',
                    'compose_path': str(live_compose),
                    'compose_present': True,
                    'compose_sha256': '0' * 64,
                    'compose_bytes': 1,
                    'file_digests': {'mega2.env': {'sha256': '', 'bytes': 10}},
                })),
                ('file_bool_bytes', json.dumps({
                    'version': 1,
                    'kind': 'first-install',
                    'compose_path': str(live_compose),
                    'compose_present': True,
                    'compose_sha256': '0' * 64,
                    'compose_bytes': 1,
                    'file_digests': {'mega2.env': {'sha256': '0' * 64, 'bytes': True}},
                })),
                ('compose_empty_sha256', json.dumps({
                    'version': 1,
                    'kind': 'first-install',
                    'compose_path': str(live_compose),
                    'compose_present': True,
                    'compose_sha256': '',
                    'compose_bytes': 1,
                    'file_digests': {},
                })),
                ('compose_bool_bytes', json.dumps({
                    'version': 1,
                    'kind': 'first-install',
                    'compose_path': str(live_compose),
                    'compose_present': True,
                    'compose_sha256': '0' * 64,
                    'compose_bytes': True,
                    'file_digests': {},
                })),
            ):
                with self.subTest(malformed_publish_tx=bad_tx_name):
                    write_secret(sec_root / sm.PUBLISH_TX, bad_tx_payload)
                    with self.assertRaisesRegex(sm.Refusal, '^INVALID_PUBLISH_RECORD$'):
                        sm._validate_publish_tx_read_only(sec_root, live_compose)
                    with patch.dict(os.environ, env, clear=False):
                        out_bad, err_bad = io.StringIO(), io.StringIO()
                        self.assertEqual(app.cli_main([*cli_flags, '--dry-run'], environ=env, stdout=out_bad, stderr=err_bad), 2)
                        self.assertEqual(json.loads(err_bad.getvalue())['error']['code'], 'INVALID_PUBLISH_RECORD')

    def test_dl27_r36_gc06_other_project_state_pending_identity_and_cli_state_inference(self):
        # Claude P2-2: kill high-impact GC-06 survivors across:
        # (a) other-project deploy-state.json untouched + wizard refusal via .generation.json + config show,
        # (b) same-project persistence of external_prebuilt/sslmode + sm.cli_state .generation.json inference,
        # (c) .website-db-init.pending.json identity mismatch on migrator_role, business_megaui, admin_role, cluster.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            dep = tmp / 'deploy'
            dep.mkdir(mode=0o700)
            bindir = tmp / 'bin'
            bindir.mkdir()
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'local_pg_password'}},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'depends_on': {'postgres': {}, 'redis': {}},
                        'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:local_pg_password@postgres:5432/mega2'},
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
            }
            megaui_model = {
                'services': {
                    **storage_model['services'],
                    'megaui-next': {
                        'image': 'megaui:1',
                        'depends_on': {'website-db-init': {'condition': 'service_completed_successfully'}},
                        'environment': {'DATABASE_URL': 'postgres://megaui:local_pg_password@postgres:5432/website'},
                    },
                    'megaui-collab': {
                        'image': 'megaui-collab:1',
                    },
                    'website-db-init': {
                        'image': 'node:20',
                        'command': ['sh', '-ec', legacy_website_db_init_node_wrapper()],
                        'depends_on': {'postgres': {'condition': 'service_healthy'}},
                        'environment': {'DATABASE_URL': 'postgres://migrator:local_pg_password@postgres:5432/website'},
                    },
                },
                'volumes': dict(storage_model['volumes']),
            }
            (tmp / 'storage.json').write_text(json.dumps(storage_model), encoding='utf-8')
            (tmp / 'megaui.json').write_text(json.dumps(megaui_model), encoding='utf-8')
            fail_init_flag = tmp / 'fail_init'
            fail_init_flag.write_text('1', encoding='utf-8')
            write_psql_stub(bindir / 'psql', fail_web=fail_init_flag, rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  has_fmt=0; has_up=0\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--format" ]; then has_fmt=1; fi\n'
                '    if [ "$arg" = "up" ]; then has_up=1; fi\n'
                '  done\n'
                '  if [ "$has_fmt" = "1" ]; then\n'
                '    for arg in "$@"; do\n'
                '      case "$arg" in\n'
                '        *megaui*|*pendproj*) cat "' + str(tmp / 'megaui.json') + '"; exit 0 ;;\n'
                '      esac\n'
                '    done\n'
                '    cat "' + str(tmp / 'storage.json') + '"; exit 0\n'
                '  fi\n'
                '  if [ "$has_up" = "1" ] && [ "$3" = "pendproj" ] && [ -e "' + str(fail_init_flag) + '" ]; then\n'
                '    echo "website-db-init failed" >&2; exit 2\n'
                '  fi\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            # (a) Other-project deploy-state.json ('beta') stays untouched on '-p alpha' external install.
            beta_state_path = dep / 'deploy-state.json'
            beta_saved = options_schema.load_state(
                environ={},
                cli_values={'deployment.project_name': 'beta', 'deployment.mode': 'megaui', 'deployment.deploy_dir': str(dep)},
            )
            config_loader.save_explicit_state(beta_saved, beta_state_path, environ={})
            beta_bytes_before = beta_state_path.read_bytes()

            app_f = write_secret(tmp / 'app.dsn', url('app', 'a').replace('sslmode=require', 'sslmode=verify-full'))
            adm_f = write_secret(tmp / 'adm.dsn', url('control', 'postgres').replace('sslmode=require', 'sslmode=verify-full'))
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(dep),
            }
            alpha_args = [
                '--non-interactive', '--mode', 'storage-only',
                '--set', 'deployment.project_name=alpha',
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=true',
                '--set', 'database.sslmode=verify-full',
                '--set', f'compose.file={tmp / "storage.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            with patch.dict(os.environ, env, clear=False):
                with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO) as err_a:
                    self.assertEqual(app.cli_main(alpha_args, environ=env, stderr=err_a), 0, err_a.getvalue())
            self.assertEqual(beta_state_path.read_bytes(), beta_bytes_before)

            # Wizard refuses alpha via .generation.json even though deploy-state.json belongs to beta.
            gw_alpha = dep / 'secrets' / 'alpha'
            wiz_check = subprocess.run(
                [
                    'bash', '-c',
                    f'set -euo pipefail\n'
                    f'export HOME="{tmp}" TMPDIR="{tmp}" MEGA2_DEPLOY_LANG="en" MEGA2_DEPLOY_DIR="{dep}"\n'
                    f'{WIZARD_BOOTSTRAP}\n'
                    f'TMP_DIR="{tmp}"; TUI_LOG="{tmp}/tui.log"\n'
                    f'STATE_DIR="{dep}"; DEPLOY_DIR="{dep}"\n'
                    f'GATEWAY_DIR="{gw_alpha}"; AUTHORITY_ROOT="{gw_alpha}"\n'
                    'PROJECT="alpha"\n'
                    'PLATFORM="linux"\n'
                    'MODE="storage"\n'
                    'ACCESS="local"\n'
                    'VOLUME_ACTION="create"\n'
                    'dl06_validate_scope_evidence() { :; }\n'
                    'die() { echo "$1" >&2; exit 2; }\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n',
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(wiz_check.returncode, 2, wiz_check.stderr)
            self.assertIn('DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED', wiz_check.stderr)

            # config show -p alpha infers database.mode=external from .generation.json.
            out_show, err_show = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, env, clear=False):
                rc_show = app.cli_main(['config', 'show', '--set', 'deployment.project_name=alpha'], environ=env, stdout=out_show, stderr=err_show)
            self.assertEqual(rc_show, 0, err_show.getvalue())
            self.assertEqual(json.loads(out_show.getvalue())['values']['database.mode'], 'external')

            # (b) sm.cli_state infers database.mode=external from .generation.json when deploy-state.json is for another project.
            with patch.dict(os.environ, env, clear=False):
                with self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_MISSING_ADMIN_URL$'):
                    sm.cli_state(['--non-interactive', '-p', 'alpha', '--deploy-dir', str(dep), '--mode', 'storage-only'])

            # Same-project install persists database.external_prebuilt and database.sslmode into deploy-state.json.
            gamma_args = [
                '--non-interactive', '--mode', 'storage-only',
                '--set', 'deployment.project_name=gammapersist',
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=true',
                '--set', 'database.sslmode=verify-full',
                '--set', f'compose.file={tmp / "storage.json"}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            dep_gamma = tmp / 'deploy_gamma'
            env_gamma = dict(env, MEGA2_DEPLOY_DIR=str(dep_gamma))
            with patch.dict(os.environ, env_gamma, clear=False):
                with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO) as err_g:
                    self.assertEqual(app.cli_main(gamma_args, environ=env_gamma, stderr=err_g), 0, err_g.getvalue())
            gamma_saved = json.loads((dep_gamma / 'deploy-state.json').read_text(encoding='utf-8'))['values']
            self.assertEqual(gamma_saved['database.mode'], 'external')
            self.assertIs(gamma_saved['database.external_prebuilt'], True)
            self.assertEqual(gamma_saved['database.sslmode'], 'verify-full')

            # (c) Failed first website migration leaves .website-db-init.pending.json; changing any of
            # migrator_role, business_megaui, admin_role (db_init_admin), or cluster raises ROTATION_REQUIRED.
            dep_pend = tmp / 'deploy_pend'
            env_pend = dict(env, MEGA2_DEPLOY_DIR=str(dep_pend))
            base_urls = {k: v.replace('@pg.invalid/', '@pg2.invalid:5432/') for k, v in config().items()}
            write_psql_stub(bindir / 'psql', fail_web=fail_init_flag, rotation_auth=True, extra_controls=('engine',))
            pend_files = {k: write_secret(tmp / f'pend_{k.split(".")[-1]}.dsn', v) for k, v in base_urls.items()}
            pend_args = [
                '--non-interactive', '--mode', 'megaui',
                '--set', 'deployment.project_name=pendproj',
                '--set', 'database.mode=external',
                '--set', f'compose.file={tmp / "megaui.json"}',
                *[arg for k, path in pend_files.items() for arg in ('--secret-file', f'{k}={path}')],
            ]
            with patch.dict(os.environ, env_pend, clear=False):
                with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO) as err_p:
                    rc_p = app.cli_main(pend_args, environ=env_pend, stderr=err_p)
                self.assertEqual(rc_p, 2, err_p.getvalue())
                self.assertEqual(json.loads(err_p.getvalue())['error']['code'], 'COMPOSE_UP_FAILED')
                pend_root = dep_pend / 'secrets' / 'pendproj'
                self.assertTrue((pend_root / sm.WEBSITE_INIT_PENDING).is_file())

                for case_name, mut_fn in (
                    ('migrator_role', lambda u: dict(u, **{'database.external_migrator_url': url('migrate_other', 'web').replace('@pg.invalid/', '@pg2.invalid:5432/')})),
                    ('business_megaui', lambda u: dict(u, **{'database.external_megaui_url': url('web_other', 'web').replace('@pg.invalid/', '@pg2.invalid:5432/')})),
                    ('admin_role', lambda u: dict(u, **{'database.external_db_init_admin_url': url('init_other', 'postgres').replace('@pg.invalid/', '@pg2.invalid:5432/')})),
                    ('cluster', lambda u: {k: v.replace('@pg2.invalid:5432/', '@pg3.invalid:5432/') for k, v in u.items()}),
                ):
                    with self.subTest(pending_identity_change=case_name):
                        write_psql_stub(
                            bindir / 'psql',
                            fail_web=fail_init_flag,
                            rotation_auth=True,
                            extra_controls=('engine',),
                            migrator_user='migrate_other' if case_name == 'migrator_role' else 'migrate',
                        )
                        mut_urls = mut_fn(base_urls)
                        mut_files = {k: write_secret(tmp / f'mut_{case_name}_{k.split(".")[-1]}.dsn', v) for k, v in mut_urls.items()}
                        with self.assertRaisesRegex(sm.Refusal, '^ROTATION_REQUIRED$'):
                            sm.cli([
                                '--non-interactive', '-p', 'pendproj', '--deploy-dir', str(dep_pend), '--mode', 'megaui',
                                '--set', 'database.mode=external',
                                '--set', f'compose.file={tmp / "megaui.json"}',
                                *[arg for k, path in mut_files.items() for arg in ('--secret-file', f'{k}={path}')],
                            ])

    def test_dl27_r37_external_unset_locked_and_project_guarded(self):
        # Codex P1: external --unset persists inside install.lock during _persist_external_topology_state,
        # never writes deploy-state.json outside the lock, and leaves foreign-project state byte-identical.
        import fcntl
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            dep = tmp / 'deploy'
            dep.mkdir(mode=0o700)
            bindir = tmp / 'bin'
            bindir.mkdir()
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'local_pg_password'}},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'depends_on': {'postgres': {}, 'redis': {}},
                        'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:local_pg_password@postgres:5432/mega2'},
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
            }
            compose_f = tmp / 'storage.json'
            compose_f.write_text(json.dumps(storage_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--format" ]; then cat "' + str(compose_f) + '"; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            app_f = write_secret(tmp / 'app.dsn', url('app', 'a').replace('sslmode=require', 'sslmode=verify-full'))
            adm_f = write_secret(tmp / 'adm.dsn', url('control', 'postgres').replace('sslmode=require', 'sslmode=verify-full'))
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(dep),
            }

            # (a) Foreign-project deploy-state.json ('beta' with database.sslmode=verify-full) stays byte-identical
            # when 'alpha' runs external install with --unset database.sslmode.
            beta_state_path = dep / 'deploy-state.json'
            beta_saved = options_schema.load_state(
                environ={},
                cli_values={
                    'deployment.project_name': 'beta',
                    'deployment.mode': 'megaui',
                    'deployment.deploy_dir': str(dep),
                    'database.sslmode': 'verify-full',
                },
            )
            config_loader.save_explicit_state(beta_saved, beta_state_path, environ={})
            beta_bytes_before = beta_state_path.read_bytes()

            alpha_args = [
                '--non-interactive', '--mode', 'storage-only',
                '--set', 'deployment.project_name=alpha',
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=true',
                '--unset', 'database.sslmode',
                '--set', f'compose.file={compose_f}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            with patch.dict(os.environ, env, clear=False):
                with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO) as err_a:
                    self.assertEqual(app.cli_main(alpha_args, environ=env, stderr=err_a), 0, err_a.getvalue())
            self.assertEqual(beta_state_path.read_bytes(), beta_bytes_before)

            # (b) Same-project --unset applies inside install.lock in the single guarded topology write,
            # with zero unlocked post-lock unset_saved_values / save_state writes.
            dep2 = tmp / 'deploy2'
            dep2.mkdir(mode=0o700)
            env2 = dict(env, MEGA2_DEPLOY_DIR=str(dep2))
            alpha_state_path = dep2 / 'deploy-state.json'
            alpha_saved = options_schema.load_state(
                environ={},
                cli_values={
                    'deployment.project_name': 'alpha',
                    'deployment.mode': 'storage-only',
                    'deployment.deploy_dir': str(dep2),
                    'database.mode': 'external',
                    'database.sslmode': 'verify-full',
                    'images.pull_policy': 'missing',
                },
                require_external_secrets=False,
            )
            config_loader.save_explicit_state(alpha_saved, alpha_state_path, environ={})
            lock_path = dep2 / 'secrets' / 'alpha' / 'install.lock'
            real_save = options_schema.save_state
            save_lock_states = []

            def spy_save(st, target, environ=None):
                fd = os.open(str(lock_path), os.O_RDONLY)
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        save_lock_states.append(False)
                    except BlockingIOError:
                        save_lock_states.append(True)
                finally:
                    os.close(fd)
                return real_save(st, target, environ=environ)

            with patch.dict(os.environ, env2, clear=False), \
                    patch.object(config_loader, 'unset_saved_values', side_effect=AssertionError('must not unset outside lock')), \
                    patch.object(options_schema, 'save_state', side_effect=spy_save):
                with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO) as err_b:
                    rc_b = app.cli_main(
                        [
                            '--non-interactive', '--mode', 'storage-only',
                            '--set', 'deployment.project_name=alpha',
                            '--set', 'database.mode=external',
                            '--unset', 'database.sslmode',
                            '--unset', 'images.pull_policy',
                            '--set', f'compose.file={compose_f}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ],
                        environ=env2,
                        stderr=err_b,
                    )
                    self.assertEqual(rc_b, 0, err_b.getvalue())
            self.assertEqual(save_lock_states, [True])
            persisted_alpha = json.loads(alpha_state_path.read_text(encoding='utf-8'))['values']
            self.assertEqual(persisted_alpha['database.mode'], 'external')
            self.assertNotIn('database.sslmode', persisted_alpha)
            self.assertNotIn('images.pull_policy', persisted_alpha)

    def test_dl27_concurrent_projects_serialize_shared_deploy_state_and_preserve_winner(self):
        # Codex P1: concurrent external installs for distinct projects ('alpha' and 'beta') sharing an initially
        # absent deploy-state.json serialize ownership check, read, and write under a shared lock so the loser
        # observes the winner and leaves the winner's deploy-state.json intact.
        import re, threading
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            dep = tmp / 'shared-deploy'
            dep.mkdir(mode=0o700)
            bindir = tmp / 'bin'
            bindir.mkdir()
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'local_pg_password'}},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'depends_on': {'postgres': {}, 'redis': {}},
                        'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:local_pg_password@postgres:5432/mega2'},
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
            }
            compose_f = tmp / 'storage.json'
            compose_f.write_text(json.dumps(storage_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--format" ]; then cat "' + str(compose_f) + '"; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            app_f = write_secret(tmp / 'app.dsn', url('app', 'a').replace('sslmode=require', 'sslmode=verify-full'))
            adm_f = write_secret(tmp / 'adm.dsn', url('control', 'postgres').replace('sslmode=require', 'sslmode=verify-full'))
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(dep),
            }
            shared_state_path = dep / 'deploy-state.json'
            self.assertFalse(shared_state_path.exists())

            persist_barrier = threading.Barrier(2, timeout=15)
            loser_arrived = threading.Event()
            saver_calls = []
            saver_lock = threading.Lock()
            real_persist = sm._persist_external_topology_state

            def synchronized_persist(st, **kwargs):
                persist_barrier.wait()
                return real_persist(st, **kwargs)

            def racing_state_saver(st, target, environ=None):
                proj = st['values']['deployment.project_name']
                with saver_lock:
                    saver_calls.append(proj)
                loser_arrived.wait(timeout=2)
                return options_schema.save_state(st, target, environ=environ)

            def wrap_locked(*args, **kwargs):
                # Mark when the second thread reaches locked_saved_state while the winner is inside state_saver.
                if len(saver_calls) >= 1:
                    loser_arrived.set()
                return real_locked(*args, **kwargs)

            real_locked = options_schema.locked_saved_state
            results = {}
            errors = {}
            outputs = {}
            secret_vals = (app_f.read_text(encoding='utf-8').strip(), adm_f.read_text(encoding='utf-8').strip())

            def _redact_diag(text):
                for secret in secret_vals:
                    if secret:
                        text = text.replace(secret, '<REDACTED>')
                return re.sub(r'(postgres(?:ql)?://[^:/@\s]+:)[^@\s]+(@)', r'\1<REDACTED>\2', text)

            def run_project(proj_name):
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                try:
                    rc = app.cli_main(
                        [
                            '--non-interactive', '--mode', 'storage-only',
                            '--set', f'deployment.project_name={proj_name}',
                            '--set', 'database.mode=external',
                            '--set', 'database.external_prebuilt=true',
                            '--set', 'database.sslmode=verify-full',
                            '--set', f'compose.file={compose_f}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ],
                        environ=env,
                        stdout=out_buf,
                        stderr=err_buf,
                        state_saver=racing_state_saver,
                    )
                    results[proj_name] = rc
                except BaseException as exc:
                    errors[proj_name] = exc
                finally:
                    outputs[proj_name] = {
                        'stdout': _redact_diag(out_buf.getvalue()),
                        'stderr': _redact_diag(err_buf.getvalue()),
                    }

            with patch.dict(os.environ, env, clear=False), \
                    patch.object(sm, '_persist_external_topology_state', side_effect=synchronized_persist), \
                    patch.object(options_schema, 'locked_saved_state', side_effect=wrap_locked):
                t_alpha = threading.Thread(target=run_project, args=('alpha',))
                t_beta = threading.Thread(target=run_project, args=('beta',))
                t_alpha.start()
                t_beta.start()
                t_alpha.join(timeout=20)
                t_beta.join(timeout=20)

            self.assertEqual(errors, {}, outputs)
            self.assertEqual(results, {'alpha': 0, 'beta': 0}, outputs)
            self.assertEqual(len(saver_calls), 1)
            winner = saver_calls[0]
            self.assertIn(winner, ('alpha', 'beta'))
            saved_doc = json.loads(shared_state_path.read_text(encoding='utf-8'))
            self.assertEqual(saved_doc['values']['deployment.project_name'], winner)

    def test_dl27_config_show_effective_dry_run_reads_secret_fd_once(self):
        # Codex P2: `config show --set deployment.dry_run=true --secret-fd ...` must not replay one-shot
        # pipe-backed secret FDs a second time, matching explicit `--dry-run`.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            dep = tmp / 'dep'
            dep.mkdir(mode=0o700)
            bindir = tmp / 'bin'
            bindir.mkdir()
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'local_pg_password'}},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                    'rustfs-init': {'image': 'rustfs:1'},
                    'mega2': {'image': 'mega2:1', 'depends_on': {'postgres': {}, 'redis': {}}, 'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:local_pg_password@postgres:5432/mega2'}},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
            }
            compose_f = tmp / 'storage.json'
            compose_f.write_text(json.dumps(storage_model), encoding='utf-8')
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--format" ]; then cat "' + str(compose_f) + '"; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}
            adm_dsn = url('control', 'postgres')
            app_dsn = url('app', 'a')
            cases = (
                ('implicit_dry_run_db_pw', {'3': 'fixture-value'}, ['config', 'show', '--set', 'deployment.dry_run=true', '--secret-fd', 'database.password=3'], False),
                ('explicit_dry_run_db_pw', {'3': 'fixture-value'}, ['config', 'show', '--dry-run', '--secret-fd', 'database.password=3'], False),
                ('implicit_dry_run_ext_dsn', {'3': adm_dsn, '4': app_dsn}, ['config', 'show', '--mode', 'storage-only', '--set', f'compose.file={compose_f}', '--set', 'deployment.dry_run=true', '--set', 'database.mode=external', '--secret-fd', 'database.external_admin_url=3', '--secret-fd', 'database.external_mega2_url=4'], True),
                ('explicit_dry_run_ext_dsn', {'3': adm_dsn, '4': app_dsn}, ['config', 'show', '--mode', 'storage-only', '--set', f'compose.file={compose_f}', '--dry-run', '--set', 'database.mode=external', '--secret-fd', 'database.external_admin_url=3', '--secret-fd', 'database.external_mega2_url=4'], True),
            )
            results = {}
            for name, fd_map, cli_args, is_ext in cases:
                with self.subTest(case=name):
                    fd_setup = []
                    for target_fd_str, s_val in fd_map.items():
                        fd_setup.append(
                            f'r_fd, w_fd = os.pipe()\n'
                            f'if r_fd != {target_fd_str}:\n'
                            f'    os.dup2(r_fd, {target_fd_str})\n'
                            f'    os.close(r_fd)\n'
                            f'os.write(w_fd, ({json.dumps(s_val)} + "\\n").encode("utf-8"))\n'
                            f'os.close(w_fd)\n'
                        )
                    script_body = (
                        'import io, json, os, sys\n'
                        f'sys.path.insert(0, {json.dumps(str(STAGE / "scripts"))})\n'
                        'from deploy_local.py import app\n'
                        + ''.join(fd_setup) +
                        'out, err = io.StringIO(), io.StringIO()\n'
                        f'rc = app.cli_main({json.dumps(cli_args)}, environ={json.dumps(env)}, stdout=out, stderr=err)\n'
                        'print(json.dumps({"rc": rc, "out": out.getvalue(), "err": err.getvalue()}))\n'
                    )
                    proc = subprocess.run(
                        [sys.executable, '-I', '-B', '-c', script_body],
                        env=env, capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    payload = json.loads(proc.stdout)
                    self.assertEqual(payload['rc'], 0, payload['err'])
                    doc = json.loads(payload['out'])
                    self.assertTrue(doc['values']['deployment.dry_run'])
                    key = 'database.external_admin_url' if is_ext else 'database.password'
                    self.assertEqual(doc['values'][key], '<redacted>')
                    self.assertEqual(doc['provenance'][key], 'secret-fd')
                    results[name] = doc['values']
            self.assertEqual(results['implicit_dry_run_db_pw'], results['explicit_dry_run_db_pw'])
            self.assertEqual(results['implicit_dry_run_ext_dsn'], results['explicit_dry_run_ext_dsn'])

    def test_dl27_codex_p2_wizard_generation_json_fail_closed_and_under_lock_recheck(self):
        # Codex P2: wizard topology guard must fail closed on symlink/nonregular/unreadable/malformed/.generation.json
        # or failing run_python_code, preserve absent and valid legacy .generation.json, and recheck under install.lock.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            base_state = tmp / 'wiz-gen-state'
            base_state.mkdir(mode=0o700)
            gw_dir = base_state / 'secrets' / 'alpha'
            gw_dir.mkdir(parents=True, mode=0o700)
            valid_target = tmp / 'valid-gen-target.json'
            valid_target.write_text(json.dumps({'version': 1, 'complete': True, 'files': ['mega2.env']}), encoding='utf-8')

            def run_apply(gen_setup, *, hook='', sentinel_mode='scope'):
                gen_path = gw_dir / '.generation.json'
                lock_path = gw_dir / 'install.lock'
                for p in (gen_path, lock_path):
                    if os.path.lexists(p):
                        if p.is_dir() and not p.is_symlink():
                            p.rmdir()
                        else:
                            if not p.is_symlink():
                                os.chmod(p, 0o600)
                            p.unlink()
                gen_setup(gen_path)
                scope_body = (
                    'dl06_validate_scope_evidence() { echo "REACHED_SCOPE" >&2; return 77; }\n'
                    if sentinel_mode == 'scope'
                    else hook
                )
                script = (
                    'set -euo pipefail\n'
                    f'export HOME="{tmp}" TMPDIR="{tmp}" MEGA2_DEPLOY_LANG="en" MEGA2_DEPLOY_DIR="{base_state}"\n'
                    f'{WIZARD_BOOTSTRAP}\n'
                    f'TMP_DIR="{tmp}"; TUI_LOG="{tmp}/tui.log"\n'
                    f'STATE_DIR="{base_state}"; DEPLOY_DIR="{base_state}"\n'
                    f'GATEWAY_DIR="{gw_dir}"; AUTHORITY_ROOT="{gw_dir}"\n'
                    'PROJECT="alpha"; PLATFORM="linux"; MODE="storage"; ACCESS="local"; VOLUME_ACTION="create"; PORT_MEGA2="9000"\n'
                    f'{scope_body}'
                    'run_builder() { echo "REACHED_BUILDER" >&2; exit 88; }\n'
                    'die() { echo "$1" >&2; exit 2; }\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                )
                return subprocess.run(['bash', '-c', script], capture_output=True, text=True, check=False)

            refuse_cases = [
                ('truncated', lambda p: p.write_text('{"database_mode":"external', encoding='utf-8'), ''),
                ('list_json', lambda p: p.write_text('["external"]', encoding='utf-8'), ''),
                ('bad_db_mode_type', lambda p: p.write_text(json.dumps({'database_mode': 123}), encoding='utf-8'), ''),
                ('symlink_valid', lambda p: os.symlink(str(valid_target), p), ''),
                ('dangling_symlink', lambda p: os.symlink(str(tmp / 'missing-gen.json'), p), ''),
                ('nonregular_dir', lambda p: p.mkdir(), ''),
                ('external_mode', lambda p: p.write_text(json.dumps({'version': 1, 'database_mode': 'external'}), encoding='utf-8'), ''),
                (
                    'py_fail',
                    lambda p: p.write_text(json.dumps({'version': 1, 'complete': True, 'files': ['mega2.env']}), encoding='utf-8'),
                    'dl06_validate_scope_evidence() { echo "REACHED_SCOPE" >&2; return 77; }\n'
                    'orig_rpc() { run_python_code "$@"; }\n'
                    'seen_rpc=0\n'
                    'run_python_code() { seen_rpc=$((seen_rpc + 1)); if [ "$seen_rpc" -eq 1 ]; then return 1; fi; orig_rpc "$@"; }\n',
                ),
            ]
            if os.geteuid() != 0:
                refuse_cases.append((
                    'unreadable',
                    lambda p: (p.write_text(json.dumps({'version': 1, 'complete': True, 'files': ['mega2.env']}), encoding='utf-8'), p.chmod(0o000)),
                    '',
                ))
            for label, setup_fn, extra_hook in refuse_cases:
                with self.subTest(refuse_case=label):
                    if extra_hook:
                        proc = run_apply(setup_fn, hook=extra_hook, sentinel_mode='custom')
                    else:
                        proc = run_apply(setup_fn)
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertNotIn('REACHED_SCOPE', proc.stderr)
                    self.assertFalse((gw_dir / 'install.lock').exists())
                    if label == 'external_mode':
                        self.assertIn('DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED', proc.stderr)

            # Absent and valid legacy .generation.json must pass the topology guard and reach the scope sentinel.
            for label, setup_fn in (
                ('absent', lambda _p: None),
                ('valid_legacy', lambda p: p.write_text(json.dumps({'version': 1, 'complete': True, 'files': ['mega2.env']}), encoding='utf-8')),
            ):
                with self.subTest(allow_case=label):
                    proc = run_apply(setup_fn)
                    self.assertEqual(proc.returncode, 77, proc.stderr)
                    self.assertIn('REACHED_SCOPE', proc.stderr)
                    self.assertFalse((gw_dir / 'install.lock').exists())

            # Under-lock recheck: absent before lock, mutated to external or truncated before lock acquisition -> exit 2 before builder.
            for label, payload in (
                ('race_external', json.dumps({'version': 1, 'database_mode': 'external'})),
                ('race_truncated', '{"database_mode":'),
            ):
                with self.subTest(under_lock_race=label):
                    race_hook = (
                        'dl06_validate_scope_evidence() {\n'
                        f'  printf %s {json.dumps(payload)} > "$GATEWAY_DIR/.generation.json"\n'
                        '  return 0\n'
                        '}\n'
                    )
                    proc = run_apply(lambda _p: None, hook=race_hook, sentinel_mode='custom')
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertNotIn('REACHED_BUILDER', proc.stderr)
                    if label == 'race_external':
                        self.assertIn('DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED', proc.stderr)

    def test_dl27_claude_p2_cross_process_flock_and_unset_saved_values_concurrency(self):
        # Claude P2-1 & P2-2: cross-process subprocess barrier tests pinning fcntl.flock inside
        # options_schema.locked_saved_state (mutant L4) and locked_saved_state around config_loader.unset_saved_values (mutant L2).
        import time
        scripts_dir = str(STAGE / 'scripts')
        with TemporaryDirectory() as temp:
            tmp = Path(temp)

            # A. Cross-process mutual exclusion on options_schema.locked_saved_state (kills L4).
            lock_state = tmp / 'xproc-lock' / 'deploy-state.json'
            lock_state.parent.mkdir(mode=0o700)
            barrier_dir = tmp / 'barrier-a'
            barrier_dir.mkdir()
            log_path = tmp / 'lock-events.jsonl'
            worker_a_script = (
                'import json, pathlib, sys, time\n'
                f'sys.path.insert(0, {json.dumps(scripts_dir)})\n'
                'from deploy_local.py import options_schema\n'
                'name, state_p, bdir, log_p = sys.argv[1:5]\n'
                'pathlib.Path(bdir, f"ready-{name}").write_text("1", encoding="utf-8")\n'
                'deadline = time.monotonic() + 10.0\n'
                'while not (pathlib.Path(bdir, "ready-A").exists() and pathlib.Path(bdir, "ready-B").exists()):\n'
                '    assert time.monotonic() < deadline, "barrier timeout"\n'
                '    time.sleep(0.01)\n'
                'with options_schema.locked_saved_state(state_p):\n'
                '    enter_t = time.monotonic()\n'
                '    time.sleep(0.35)\n'
                '    exit_t = time.monotonic()\n'
                '    with open(log_p, "a", encoding="utf-8") as fh:\n'
                '        fh.write(json.dumps({"name": name, "enter": enter_t, "exit": exit_t}) + "\\n")\n'
            )
            p_a = subprocess.Popen(
                [sys.executable, '-I', '-B', '-c', worker_a_script, 'A', str(lock_state), str(barrier_dir), str(log_path)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            p_b = subprocess.Popen(
                [sys.executable, '-I', '-B', '-c', worker_a_script, 'B', str(lock_state), str(barrier_dir), str(log_path)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            out_a, err_a = p_a.communicate(timeout=15)
            out_b, err_b = p_b.communicate(timeout=15)
            self.assertEqual(p_a.returncode, 0, err_a + out_a)
            self.assertEqual(p_b.returncode, 0, err_b + out_b)
            events = sorted(
                (json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines() if line.strip()),
                key=lambda item: item['enter'],
            )
            self.assertEqual(len(events), 2)
            self.assertGreaterEqual(events[1]['enter'], events[0]['exit'] - 1e-4)

            # B. Cross-process concurrent unset_saved_values on two different keys loses neither unset (kills L2 and L4).
            unset_dep = tmp / 'xproc-unset'
            unset_dep.mkdir(mode=0o700)
            unset_state = unset_dep / 'deploy-state.json'
            init_st = options_schema._blank_state()
            config_loader.apply_mapping(
                init_st,
                {'deployment.project_name': 'alpha', 'images.pull_policy': 'always', 'database.sslmode': 'require'},
                'saved',
            )
            options_schema.save_state(init_st, unset_state)
            b_unset = tmp / 'barrier-unset'
            b_unset.mkdir()
            unset_worker = (
                'import pathlib, sys, time\n'
                f'sys.path.insert(0, {json.dumps(scripts_dir)})\n'
                'from deploy_local.py import config_loader, options_schema\n'
                'role, state_p, bdir = sys.argv[1:4]\n'
                'if role == "A":\n'
                '    def slow_save(st, target, environ=None):\n'
                '        pathlib.Path(bdir, "a-in-saver").write_text("1", encoding="utf-8")\n'
                '        dl = time.monotonic() + 2.0\n'
                '        while not pathlib.Path(bdir, "b-started").exists() and time.monotonic() < dl:\n'
                '            time.sleep(0.01)\n'
                '        time.sleep(0.25)\n'
                '        return options_schema.save_state(st, target, environ=environ)\n'
                '    config_loader.unset_saved_values(state_p, ["images.pull_policy"], saver=slow_save)\n'
                'else:\n'
                '    dl = time.monotonic() + 10.0\n'
                '    while not pathlib.Path(bdir, "a-in-saver").exists():\n'
                '        assert time.monotonic() < dl, "wait a-in-saver timeout"\n'
                '        time.sleep(0.01)\n'
                '    pathlib.Path(bdir, "b-started").write_text("1", encoding="utf-8")\n'
                '    config_loader.unset_saved_values(state_p, ["database.sslmode"])\n'
            )
            u_a = subprocess.Popen(
                [sys.executable, '-I', '-B', '-c', unset_worker, 'A', str(unset_state), str(b_unset)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            u_b = subprocess.Popen(
                [sys.executable, '-I', '-B', '-c', unset_worker, 'B', str(unset_state), str(b_unset)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            u_oa, u_ea = u_a.communicate(timeout=15)
            u_ob, u_eb = u_b.communicate(timeout=15)
            self.assertEqual(u_a.returncode, 0, u_ea + u_oa)
            self.assertEqual(u_b.returncode, 0, u_eb + u_ob)
            self.assertEqual(options_schema.read_saved_values(unset_state), {'deployment.project_name': 'alpha'})

            # C. Cross-process unset_saved_values vs _persist_external_topology_state on same project preserves both updates.
            mix_dep = tmp / 'xproc-unset-vs-persist'
            mix_dep.mkdir(mode=0o700)
            mix_state = mix_dep / 'deploy-state.json'
            mix_st = options_schema._blank_state()
            config_loader.apply_mapping(
                mix_st,
                {'deployment.project_name': 'alpha', 'images.pull_policy': 'always'},
                'saved',
            )
            options_schema.save_state(mix_st, mix_state)
            b_mix = tmp / 'barrier-mix'
            b_mix.mkdir()
            mix_worker = (
                'import pathlib, sys, time\n'
                f'sys.path.insert(0, {json.dumps(scripts_dir)})\n'
                'from deploy_local.py import config_loader, options_schema, secrets_mgr as sm\n'
                'role, dep_dir, state_p, bdir = sys.argv[1:5]\n'
                'env = {"HOME": dep_dir, "MEGA2_DEPLOY_DIR": dep_dir}\n'
                'if role == "A":\n'
                '    def slow_save(st, target, environ=None):\n'
                '        pathlib.Path(bdir, "a-in-saver").write_text("1", encoding="utf-8")\n'
                '        dl = time.monotonic() + 2.0\n'
                '        while not pathlib.Path(bdir, "b-started").exists() and time.monotonic() < dl:\n'
                '            time.sleep(0.01)\n'
                '        time.sleep(0.25)\n'
                '        return options_schema.save_state(st, target, environ=environ)\n'
                '    config_loader.unset_saved_values(state_p, ["images.pull_policy"], environ=env, saver=slow_save)\n'
                'else:\n'
                '    dl = time.monotonic() + 10.0\n'
                '    while not pathlib.Path(bdir, "a-in-saver").exists():\n'
                '        assert time.monotonic() < dl, "wait a-in-saver timeout"\n'
                '        time.sleep(0.01)\n'
                '    pathlib.Path(bdir, "b-started").write_text("1", encoding="utf-8")\n'
                '    ext_st = options_schema._blank_state()\n'
                '    config_loader.apply_mapping(ext_st, {"deployment.project_name": "alpha", "deployment.deploy_dir": dep_dir, "database.mode": "external"}, "cli", environ=env)\n'
                '    options_schema.derive_values(ext_st, environ=env, require_external_secrets=False)\n'
                '    sm._persist_external_topology_state(ext_st, saved_path=state_p, environ=env)\n'
            )
            m_a = subprocess.Popen(
                [sys.executable, '-I', '-B', '-c', mix_worker, 'A', str(mix_dep), str(mix_state), str(b_mix)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            m_b = subprocess.Popen(
                [sys.executable, '-I', '-B', '-c', mix_worker, 'B', str(mix_dep), str(mix_state), str(b_mix)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            m_oa, m_ea = m_a.communicate(timeout=15)
            m_ob, m_eb = m_b.communicate(timeout=15)
            self.assertEqual(m_a.returncode, 0, m_ea + m_oa)
            self.assertEqual(m_b.returncode, 0, m_eb + m_ob)
            final_mix = options_schema.read_saved_values(mix_state)
            self.assertEqual(final_mix.get('deployment.project_name'), 'alpha')
            self.assertEqual(final_mix.get('database.mode'), 'external')
            self.assertNotIn('images.pull_policy', final_mix)
            self.assertGreater(time.monotonic(), 0)

    def test_dl27_r41_codex_p2_2_storage_only_port_override_and_dry_run_parity(self):
        # Codex P2-2: storage-only external install & --dry-run with ports.redis=16381 and extra
        # megaui-next / megaui-collab services passes selected services to ports_override_model while
        # retaining the full service graph for volume ownership validation.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }
            full_compose = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24', 'ports': ['127.0.0.1:15433:5432']},
                    'redis': {'image': 'redis:8.10.1-alpine3.23', 'ports': ['127.0.0.1:16380:6379']},
                    'rustfs': {'image': 'rustfs/rustfs:1.0.7', 'ports': ['127.0.0.1:29000:9000']},
                    'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                    **upgrade_jobs("genedna/mega2:latest"),
                    'mega2': {
                        'image': 'genedna/mega2:latest',
                        'network_mode': 'host',
                        'environment': {
                            'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2',
                            'MEGA_REDIS__URL': 'redis://127.0.0.1:16380',
                            'MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL': 'http://127.0.0.1:29000',
                            'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID': 'rustfs',
                            'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfs_secret',
                        },
                        'command': ['service', 'http', '--host', '127.0.0.1', '-p', '9000'],
                        'healthcheck': {'test': ['CMD', 'curl', '-fsS', 'http://127.0.0.1:9000/api/openapi.json']},
                    },
                    'megaui-collab': {
                        'image': 'genedna/megaui-collab:latest',
                        'network_mode': 'host',
                        'environment': {'MEGA_COLLAB_PORT': '7002', 'MEGA_COLLAB_BIND': '127.0.0.1', 'MEGA_COLLAB_INTERNAL_TOKEN': 'tok'},
                        'volumes': [{'type': 'volume', 'source': 'collab_data', 'target': '/data'}],
                    },
                    'megaui-next': {
                        'image': 'genedna/megaui:latest',
                        'network_mode': 'host',
                        'environment': {'DATABASE_URL': 'postgresql://mega2:x@127.0.0.1:15433/megaui', 'PORT': '7001'},
                        'volumes': [{'type': 'volume', 'source': 'web_data', 'target': '/data'}],
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-redis': {}, 'mega2-rustfs': {}, 'mega2-data': {}, 'collab_data': {}, 'web_data': {}},
            }
            compose_path = tmp / 'full-compose.json'
            compose_path.write_text(json.dumps(full_compose), encoding='utf-8')

            port_configs_seen = []
            owner_svcs_seen = []
            orig_ports_override = compose_gen.ports_override_model
            orig_validate_own = sm._validate_external_volume_ownership

            def spy_ports(st, config=None, *, include_gateway=False, prior_state=None):
                port_configs_seen.append(sorted(((config or {}).get('services') or {}).keys()))
                return orig_ports_override(st, config=config, include_gateway=include_gateway, prior_state=prior_state)

            def spy_ownership(project, mdl, *, excluded_services=None):
                owner_svcs_seen.append((sorted(((mdl or {}).get('services') or {}).keys()), sorted(excluded_services or ())))
                return orig_validate_own(project, mdl, excluded_services=excluded_services)

            common_args = [
                '--non-interactive', '--mode=storage-only',
                '--set', 'deployment.project_name=alpha',
                '--set', 'deployment.platform=linux',
                '--set', 'database.mode=external',
                '--set', f'compose.file={compose_path}',
                '--set', 'ports.redis=16381',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False), \
                    patch.object(compose_gen, 'ports_override_model', side_effect=spy_ports), \
                    patch.object(sm, '_validate_external_volume_ownership', side_effect=spy_ownership):
                out_dry, err_dry = io.StringIO(), io.StringIO()
                rc_dry = app.cli_main(['--dry-run', *common_args], environ=env, stdout=out_dry, stderr=err_dry)
                self.assertEqual(rc_dry, 0, err_dry.getvalue())
                self.assertFalse((deploy_dir / 'secrets' / 'alpha').exists())
                self.assertTrue(port_configs_seen)
                self.assertNotIn('megaui-next', port_configs_seen[-1])
                self.assertNotIn('megaui-collab', port_configs_seen[-1])
                self.assertNotIn('postgres', port_configs_seen[-1])
                self.assertTrue(owner_svcs_seen)
                self.assertIn('megaui-next', owner_svcs_seen[0][0])
                self.assertIn('megaui-collab', owner_svcs_seen[0][0])

                port_configs_seen.clear()
                owner_svcs_seen.clear()
                out_sm_dry = io.StringIO()
                with patch.dict(os.environ, env, clear=False):
                    from contextlib import redirect_stdout
                    with redirect_stdout(out_sm_dry):
                        sm.cli(['--dry-run', *common_args])
                self.assertFalse((deploy_dir / 'secrets' / 'alpha').exists())
                self.assertTrue(port_configs_seen)
                self.assertNotIn('megaui-next', port_configs_seen[-1])
                self.assertNotIn('megaui-collab', port_configs_seen[-1])

                port_configs_seen.clear()
                owner_svcs_seen.clear()
                out_live, err_live = io.StringIO(), io.StringIO()
                rc_live = app.cli_main(common_args, environ=env, stdout=out_live, stderr=err_live)
                self.assertEqual(rc_live, 0, err_live.getvalue())
                self.assertTrue(port_configs_seen)
                self.assertNotIn('megaui-next', port_configs_seen[-1])
                self.assertNotIn('megaui-collab', port_configs_seen[-1])
                self.assertIn('megaui-next', owner_svcs_seen[0][0])
                self.assertIn('megaui-collab', owner_svcs_seen[0][0])

            published = json.loads((deploy_dir / 'secrets' / 'alpha' / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
            self.assertNotIn('postgres', published['services'])
            self.assertNotIn('megaui-next', published['services'])
            self.assertNotIn('megaui-collab', published['services'])
            self.assertNotIn('website-db-init', published['services'])
            self.assertEqual(published['services']['redis']['ports'], ['127.0.0.1:16381:6379'])
            self.assertEqual(published['services']['mega2']['environment']['MEGA_REDIS__URL'], 'redis://127.0.0.1:16381')

    def test_dl27_r41_codex_p2_3_wizard_database_mode_enum_validation(self):
        # Codex P2-3: wizard topology check rejects non-enum database.mode / database_mode values
        # ("external ", 123, null, "") pre-lock and under install.lock while preserving absent-key and "local".
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            base_state = tmp / 'wiz-enum-state'
            base_state.mkdir(mode=0o700)
            gw_dir = base_state / 'secrets' / 'alpha'
            gw_dir.mkdir(parents=True, mode=0o700)
            state_path = base_state / 'deploy-state.json'
            gen_path = gw_dir / '.generation.json'
            lock_path = gw_dir / 'install.lock'

            def run_apply(state_doc, gen_doc, *, hook='', sentinel_mode='scope'):
                for p in (state_path, gen_path, lock_path):
                    if os.path.lexists(p):
                        os.chmod(p, 0o600)
                        p.unlink()
                if state_doc is not None:
                    state_path.write_text(json.dumps(state_doc), encoding='utf-8')
                if gen_doc is not None:
                    gen_path.write_text(json.dumps(gen_doc), encoding='utf-8')
                scope_body = (
                    'dl06_validate_scope_evidence() { echo "REACHED_SCOPE" >&2; return 77; }\n'
                    if sentinel_mode == 'scope'
                    else hook
                )
                script = (
                    'set -euo pipefail\n'
                    f'export HOME="{tmp}" TMPDIR="{tmp}" MEGA2_DEPLOY_LANG="en" MEGA2_DEPLOY_DIR="{base_state}"\n'
                    f'{WIZARD_BOOTSTRAP}\n'
                    f'TMP_DIR="{tmp}"; TUI_LOG="{tmp}/tui.log"\n'
                    f'STATE_DIR="{base_state}"; DEPLOY_DIR="{base_state}"\n'
                    f'GATEWAY_DIR="{gw_dir}"; AUTHORITY_ROOT="{gw_dir}"\n'
                    'PROJECT="alpha"; PLATFORM="linux"; MODE="storage"; ACCESS="local"; VOLUME_ACTION="create"; PORT_MEGA2="9000"\n'
                    f'{scope_body}'
                    'run_builder() { echo "REACHED_BUILDER" >&2; exit 88; }\n'
                    'die() { echo "$1" >&2; exit 2; }\n'
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                )
                return subprocess.run(['bash', '-c', script], capture_output=True, text=True, check=False)

            invalid_vals = ('external ', 123, None, '')
            for label, bad_val in (('trailing_space', 'external '), ('int', 123), ('null', None), ('empty', '')):
                with self.subTest(pre_lock_state=label):
                    proc = run_apply(
                        {'version': 1, 'values': {'deployment.project_name': 'alpha', 'database.mode': bad_val}},
                        None,
                    )
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertNotIn('REACHED_SCOPE', proc.stderr)
                    self.assertFalse(lock_path.exists())
                with self.subTest(pre_lock_gen=label):
                    proc = run_apply(
                        None,
                        {'version': 1, 'complete': True, 'files': ['mega2.env'], 'database_mode': bad_val},
                    )
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertNotIn('REACHED_SCOPE', proc.stderr)
                    self.assertFalse(lock_path.exists())
                with self.subTest(under_lock_state=label):
                    payload = json.dumps({'version': 1, 'values': {'deployment.project_name': 'alpha', 'database.mode': bad_val}})
                    hook = (
                        'dl06_validate_scope_evidence() {\n'
                        f'  printf %s {json.dumps(payload)} > "$STATE_DIR/deploy-state.json"\n'
                        '  return 0\n'
                        '}\n'
                    )
                    proc = run_apply(None, None, hook=hook, sentinel_mode='custom')
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertNotIn('REACHED_BUILDER', proc.stderr)
                with self.subTest(under_lock_gen=label):
                    payload = json.dumps({'version': 1, 'complete': True, 'files': ['mega2.env'], 'database_mode': bad_val})
                    hook = (
                        'dl06_validate_scope_evidence() {\n'
                        f'  printf %s {json.dumps(payload)} > "$GATEWAY_DIR/.generation.json"\n'
                        '  return 0\n'
                        '}\n'
                    )
                    proc = run_apply(None, None, hook=hook, sentinel_mode='custom')
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertNotIn('REACHED_BUILDER', proc.stderr)

            # Claude R42 P2-2: saved-state shape validation (non-dict, non-dict values, non-string project_name)
            # must fail closed both pre-lock and under install.lock.
            for shape_label, bad_state in (
                ('list_state', []),
                ('list_values', {'values': []}),
                ('non_str_project', {'values': {'deployment.project_name': 1, 'database.mode': 'external'}}),
            ):
                with self.subTest(pre_lock_state_shape=shape_label):
                    proc = run_apply(bad_state, None)
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertNotIn('REACHED_SCOPE', proc.stderr)
                    self.assertFalse(lock_path.exists())
                with self.subTest(under_lock_state_shape=shape_label):
                    payload = json.dumps(bad_state)
                    hook = (
                        'dl06_validate_scope_evidence() {\n'
                        f'  printf %s {json.dumps(payload)} > "$STATE_DIR/deploy-state.json"\n'
                        '  return 0\n'
                        '}\n'
                    )
                    proc = run_apply(None, None, hook=hook, sentinel_mode='custom')
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertNotIn('REACHED_BUILDER', proc.stderr)

            for allow_label, st_doc, gn_doc in (
                ('absent_both', None, None),
                ('absent_key_state', {'schema_version': 1, 'values': {'deployment.project_name': 'alpha'}}, None),
                ('local_both', {'schema_version': 1, 'values': {'deployment.project_name': 'alpha', 'database.mode': 'local'}}, {'version': 1, 'complete': True, 'files': ['mega2.env'], 'database_mode': 'local'}),
            ):
                with self.subTest(allow=allow_label):
                    proc = run_apply(st_doc, gn_doc)
                    self.assertEqual(proc.returncode, 77, proc.stderr)
                    self.assertIn('REACHED_SCOPE', proc.stderr)
                    self.assertFalse(lock_path.exists())
            del invalid_vals

    def test_dl27_r41_claude_p2_1_p2_2_cli_state_and_compose_up_stderr_tail(self):
        # Claude P2-1 & P2-2: cli_state keeps secret-file provenance clean (no intermediate cli provenance)
        # and compose up -d --wait forwards a redacted, bounded stderr tail on failure.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            biz_pw = 'UltraSecretPw99'
            adm_pw = 'UltraSecretAdmin77'
            rfs_pw = 'BareRustfsSecret42'
            biz_f = write_secret(tmp / 'biz.dsn', f'postgresql://mega2:{biz_pw}@pg.invalid/db?sslmode=require')
            adm_f = write_secret(tmp / 'adm.dsn', f'postgresql://pgadmin:{adm_pw}@pg.invalid/postgres?sslmode=require')
            rfs_f = write_secret(tmp / 'rfs.secret', rfs_pw)
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }
            compose_doc = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24', 'ports': ['127.0.0.1:15433:5432']},
                    'redis': {'image': 'redis:8.10.1-alpine3.23', 'ports': ['127.0.0.1:16380:6379']},
                    'rustfs': {'image': 'rustfs/rustfs:1.0.7', 'ports': ['127.0.0.1:29000:9000']},
                    'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                    **upgrade_jobs("genedna/mega2:latest"),
                    'mega2': {
                        'image': 'genedna/mega2:latest',
                        'network_mode': 'host',
                        'environment': {
                            'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2',
                            'MEGA_REDIS__URL': 'redis://127.0.0.1:16380',
                            'MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL': 'http://127.0.0.1:29000',
                            'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID': 'rustfs',
                            'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfs_secret',
                        },
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-redis': {}, 'mega2-rustfs': {}, 'mega2-data': {}},
            }
            compose_path = tmp / 'compose.json'
            compose_path.write_text(json.dumps(compose_doc), encoding='utf-8')
            cli_args = [
                '--non-interactive', '--mode=storage-only',
                '--set', 'deployment.project_name=alpha',
                '--set', 'deployment.platform=linux',
                '--set', 'database.mode=external',
                '--set', f'compose.file={compose_path}',
                '--secret-file', f'database.external_mega2_url={biz_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
                '--secret-file', f'secrets.rustfs_secret_key={rfs_f}',
            ]
            with patch.dict(os.environ, env, clear=False):
                st_res, _root = sm.cli_state(cli_args)
            self.assertEqual(st_res['provenance']['database.external_mega2_url'], 'secret-file')
            self.assertEqual(st_res['provenance']['database.external_admin_url'], 'secret-file')

            noisy = '\n'.join(f'noise-line-{i:02d}' for i in range(1, 26))
            long_line = 'OVERFLOW_HEAD_MARKER_' + ('X' * 1950)
            raw_stderr = (
                f'{noisy}\n'
                f'{long_line}\n'
                f'dsn=postgresql://mega2:{biz_pw}@pg.invalid/db PGPASSWORD={adm_pw}\n'
                f'RUSTFS_SECRET_KEY={rfs_pw}\n'
                'fatal: container mega2 failed healthcheck\n'
            ).encode('utf-8')

            real_run = subprocess.run

            def failing_compose_up(cmd, *a, **kw):
                if isinstance(cmd, (list, tuple)) and cmd[:2] == ['docker', 'compose'] and 'up' in cmd:
                    raise subprocess.CalledProcessError(1, cmd, stderr=raw_stderr)
                return real_run(cmd, *a, **kw)

            out_app, err_app = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False), \
                    patch.object(sm.subprocess, 'run', side_effect=failing_compose_up):
                rc = app.cli_main(cli_args, environ=env, stdout=out_app, stderr=err_app)
            self.assertEqual(rc, 2)
            err_doc = json.loads(err_app.getvalue())
            self.assertEqual(err_doc['error']['code'], 'COMPOSE_UP_FAILED')
            fwd = err_doc['error']['message']
            self.assertIn('fatal: container mega2 failed healthcheck', fwd)
            self.assertIn('<redacted>', fwd)
            self.assertNotIn(biz_pw, fwd)
            self.assertNotIn(adm_pw, fwd)
            self.assertNotIn(rfs_pw, fwd)
            self.assertIn('RUSTFS_SECRET_KEY=<redacted>', fwd)
            self.assertNotIn('OVERFLOW_HEAD_MARKER_', fwd)
            self.assertNotIn('noise-line-01', fwd)
            self.assertLessEqual(len(fwd), 2150)

            out_sm_err = io.StringIO()
            with patch.dict(os.environ, env, clear=False), \
                    patch.object(sm.subprocess, 'run', side_effect=failing_compose_up):
                from contextlib import redirect_stderr
                with redirect_stderr(out_sm_err):
                    rc_sm = sm.main(cli_args)
            self.assertEqual(rc_sm, 2)
            sm_doc = json.loads(out_sm_err.getvalue())
            self.assertEqual(sm_doc['error']['code'], 'COMPOSE_UP_FAILED')
            sm_fwd = sm_doc['error']['message']
            self.assertIn('fatal: container mega2 failed healthcheck', sm_fwd)
            self.assertIn('<redacted>', sm_fwd)
            self.assertNotIn(biz_pw, sm_fwd)
            self.assertNotIn(adm_pw, sm_fwd)
            self.assertNotIn(rfs_pw, sm_fwd)
            self.assertNotIn('OVERFLOW_HEAD_MARKER_', sm_fwd)
            self.assertNotIn('noise-line-01', sm_fwd)

    def test_dl27_r42_codex_p1_website_next_alias_excluded_in_storage_only(self):
        # Codex R42 P1: storage-only external install must exclude retired alias website-next
        # consistently across preview, storage inspection, and Compose rendering before up.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            deploy_dir = tmp / 'deploy'
            env = {
                'PATH': f'{bindir}:/bin:/usr/bin',
                'HOME': str(tmp),
                'TMPDIR': str(tmp),
                'MEGA2_DEPLOY_DIR': str(deploy_dir),
            }
            full_compose = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24', 'ports': ['127.0.0.1:15433:5432']},
                    'redis': {'image': 'redis:8.10.1-alpine3.23', 'ports': ['127.0.0.1:16380:6379']},
                    'rustfs': {'image': 'rustfs/rustfs:1.0.7', 'ports': ['127.0.0.1:29000:9000']},
                    'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                    **upgrade_jobs("genedna/mega2:latest"),
                    'mega2': {
                        'image': 'genedna/mega2:latest',
                        'network_mode': 'host',
                        'environment': {
                            'MEGA_DATABASE__DB_URL': 'postgres://mega2:x@127.0.0.1:15433/mega2',
                            'MEGA_REDIS__URL': 'redis://127.0.0.1:16380',
                            'MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL': 'http://127.0.0.1:29000',
                            'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID': 'rustfs',
                            'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': 'rustfs_secret',
                        },
                        'command': ['service', 'http', '--host', '127.0.0.1', '-p', '9000'],
                        'healthcheck': {'test': ['CMD', 'curl', '-fsS', 'http://127.0.0.1:9000/api/openapi.json']},
                    },
                    'megaui-collab': {
                        'image': 'genedna/megaui-collab:latest',
                        'network_mode': 'host',
                        'environment': {'MEGA_COLLAB_PORT': '7002', 'MEGA_COLLAB_BIND': '127.0.0.1', 'MEGA_COLLAB_INTERNAL_TOKEN': 'tok'},
                        'volumes': [{'type': 'volume', 'source': 'collab_data', 'target': '/data'}],
                    },
                    'website-next': {
                        'image': 'genedna/megaui:latest',
                        'network_mode': 'host',
                        'environment': {'DATABASE_URL': 'postgresql://mega2:x@127.0.0.1:15433/megaui', 'PORT': '7001'},
                        'volumes': [{'type': 'volume', 'source': 'web_data', 'target': '/data'}],
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-redis': {}, 'mega2-rustfs': {}, 'mega2-data': {}, 'collab_data': {}, 'web_data': {}},
            }
            compose_path = tmp / 'website-next-compose.json'
            compose_path.write_text(json.dumps(full_compose), encoding='utf-8')
            cli_args = [
                '--non-interactive', '--mode=storage-only',
                '--set', 'deployment.project_name=alpha',
                '--set', 'deployment.platform=linux',
                '--set', 'database.mode=external',
                '--set', f'compose.file={compose_path}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            with patch.dict(os.environ, env, clear=False):
                sm.cli(cli_args)
            published = json.loads((deploy_dir / 'secrets' / 'alpha' / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
            self.assertNotIn('website-next', published['services'])
            self.assertNotIn('megaui-next', published['services'])
            self.assertNotIn('megaui-collab', published['services'])
            self.assertNotIn('postgres', published['services'])
            self.assertNotIn('web_data', published.get('volumes') or {})

    def test_dl27_r42_codex_p2_implicit_yaml_dry_run_volume_ownership(self):
        # Codex R42 P2: implicit linux-storage-only-compose.yml in CWD with shared mega2-postgres
        # volume across postgres and mega2 must refuse AMBIGUOUS_VOLUME_OWNERSHIP identically across
        # standalone external --dry-run (app & sm) and install before publication.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            resolved_shared = {
                'services': {
                    'postgres': {'image': 'postgres', 'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/postgresql'}]},
                    **upgrade_jobs("example/mega2"),
                    'mega2': {'image': 'example/mega2', 'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/mega2'}]},
                    'redis': {'image': 'redis'},
                    'rustfs': {'image': 'example/rustfs'},
                    'rustfs-init': {'image': 'example/init'},
                },
                'volumes': {'mega2-postgres': {}},
            }
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                f'    if [ "$arg" = "--format" ]; then printf %s {json.dumps(json.dumps(resolved_shared))}; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            cwd_dir = tmp / 'cwd'
            cwd_dir.mkdir()
            (cwd_dir / 'linux-storage-only-compose.yml').write_text(
                'services:\n'
                '  postgres:\n'
                '    image: postgres\n'
                '    volumes:\n'
                '      - mega2-postgres:/var/lib/postgresql\n'
                '  mega2:\n'
                '    image: example/mega2\n'
                '    volumes:\n'
                '      - mega2-postgres:/var/lib/mega2\n'
                '  redis:\n'
                '    image: redis\n'
                '  rustfs:\n'
                '    image: example/rustfs\n'
                '  rustfs-init:\n'
                '    image: example/init\n'
                'volumes:\n'
                '  mega2-postgres:\n',
                encoding='utf-8',
            )
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}
            common_args = [
                '--non-interactive', '--mode', 'storage-only',
                '--set', 'deployment.project_name=alpha',
                '--set', 'deployment.platform=linux',
                '--set', 'database.mode=external',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            prev_c = os.getcwd()
            try:
                os.chdir(cwd_dir)
                # 1. Standalone external --dry-run (sm.cli and app.cli_main)
                with patch.dict(os.environ, env, clear=False), \
                        self.assertRaisesRegex(sm.Refusal, '^AMBIGUOUS_VOLUME_OWNERSHIP:'):
                    sm.cli([*common_args, '--dry-run'])
                out_app, err_app = io.StringIO(), io.StringIO()
                with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False):
                    rc_dry = app.cli_main([*common_args, '--dry-run'], environ=env, stdout=out_app, stderr=err_app)
                self.assertEqual(rc_dry, 2)
                self.assertEqual(json.loads(err_app.getvalue())['error']['code'], 'AMBIGUOUS_VOLUME_OWNERSHIP')
                # 2. Install path also refuses AMBIGUOUS_VOLUME_OWNERSHIP before publication.
                with patch.dict(os.environ, env, clear=False), \
                        self.assertRaisesRegex(sm.Refusal, '^AMBIGUOUS_VOLUME_OWNERSHIP:'):
                    sm.cli(common_args)
                self.assertFalse((dep / 'secrets' / 'alpha' / 'deploy-local.compose.yml').exists())
            finally:
                os.chdir(prev_c)

    def test_dl27_r43_reconcile_rejects_arbitrary_owned_envs_and_snapshot_keys(self):
        # Codex R42 P1: _reconcile_interrupted_publication must reject arbitrary *.env in owned_envs
        # and arbitrary keys in file_digests or legacy files before unlinking or overwriting anything.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            root = tmp / 'R'
            root.mkdir(mode=0o700)
            notes = root / 'notes.env'
            notes.write_text('OPERATOR_SECRET=keep-me\n', encoding='utf-8')
            notes.chmod(0o600)
            live_compose = root / 'deploy-local.compose.yml'
            pub_tx = root / sm.PUBLISH_TX

            # 1. Unexpected deletion via owned_envs: ["notes.env"]
            del_rec = {
                'version': 1,
                'kind': 'first-install',
                'compose_path': str(live_compose),
                'compose_present': False,
                'owned_envs': ['notes.env'],
                'file_digests': {},
            }
            sm.atomic_write(pub_tx, json.dumps(del_rec))
            with self.assertRaisesRegex(sm.Refusal, '^INVALID_PUBLISH_RECORD$'):
                sm._reconcile_interrupted_publication(root, live_compose)
            self.assertEqual(notes.read_text(encoding='utf-8'), 'OPERATOR_SECRET=keep-me\n')
            self.assertTrue(pub_tx.exists())

            # 2. Unexpected replacement via file_digests and legacy inline files map
            snap_dir = root / sm.PUBLISH_SNAP_DIR
            snap_dir.mkdir(mode=0o700)
            evil_bytes = b'EVIL=overwritten\n'
            sm.atomic_write(snap_dir / 'notes.env', evil_bytes)
            digest_rec = {
                'version': 1,
                'kind': 'first-install',
                'compose_path': str(live_compose),
                'compose_present': False,
                'owned_envs': [],
                'file_digests': {
                    'notes.env': {'sha256': hashlib.sha256(evil_bytes).hexdigest(), 'bytes': len(evil_bytes)},
                },
            }
            sm.atomic_write(pub_tx, json.dumps(digest_rec))
            with self.assertRaisesRegex(sm.Refusal, '^INVALID_PUBLISH_RECORD$'):
                sm._reconcile_interrupted_publication(root, live_compose)
            self.assertEqual(notes.read_text(encoding='utf-8'), 'OPERATOR_SECRET=keep-me\n')
            self.assertTrue(pub_tx.exists())

            legacy_rec = {
                'version': 1,
                'kind': 'first-install',
                'compose_path': str(live_compose),
                'compose_present': False,
                'files': {'notes.env': 'EVIL=legacy\n'},
            }
            sm.atomic_write(pub_tx, json.dumps(legacy_rec))
            with self.assertRaisesRegex(sm.Refusal, '^INVALID_PUBLISH_RECORD$'):
                sm._reconcile_interrupted_publication(root, live_compose)
            self.assertEqual(notes.read_text(encoding='utf-8'), 'OPERATOR_SECRET=keep-me\n')
            self.assertTrue(pub_tx.exists())

    def test_dl27_r43_stderr_short_secret_regex_and_20_line_tail_pinned(self):
        # Codex R42 P2-1 + Claude R42 P2-3:
        # 1. Short DSN password (<4 chars, e.g. 'xyz') must never appear in _format_compose_up_stderr,
        #    app.cli_main, or sm.main errors.
        # 2. Uncollected stale URL / PGPASSWORD= secrets must still be redacted by regexes.
        # 3. Short-line fixture (without 1950-char overflow) pins the 20-line tail cap.
        short_secrets = sm._collect_compose_up_secrets(
            {'database.external_mega2_url': 'postgresql://app:xyz@pg.invalid/a'}, {}
        )
        self.assertIn('xyz', short_secrets)
        short_tail = sm._format_compose_up_stderr(b'connection password: xyz\n', secrets=short_secrets)
        self.assertEqual(short_tail, '')
        self.assertNotIn('<', short_tail)

        # Claude R43 P2-3: 1-char secret suppresses entire stderr so <redacted> placement cannot leak character positions.
        one_char_secrets = sm._collect_compose_up_secrets(
            {'database.external_mega2_url': 'postgresql://app:e@pg.invalid/a'}, {}
        )
        one_char_tail = sm._format_compose_up_stderr(b'error: service mega2 exited\n', secrets=one_char_secrets)
        self.assertEqual(one_char_tail, '')
        self.assertNotIn('<redacted>', one_char_tail)

        # Codex R43 P1-1: percent-encoded DSN password (and its decoded form) must both be collected and redacted.
        enc_secrets = sm._collect_compose_up_secrets(
            {'database.external_mega2_url': 'postgresql://app:demo%40word@pg.invalid/a'}, {}
        )
        self.assertIn('demo%40word', enc_secrets)
        self.assertIn('demo@word', enc_secrets)
        enc_tail = sm._format_compose_up_stderr(b'connection password: demo%40word and demo@word\n', secrets=enc_secrets)
        self.assertNotIn('demo%40word', enc_tail)
        self.assertNotIn('demo@word', enc_tail)
        self.assertIn('<redacted>', enc_tail)

        # Short decoded form of percent-encoded password (e.g. %41%42 -> AB) must also trigger <4-char suppression.
        enc_short_secrets = sm._collect_compose_up_secrets(
            {'database.external_mega2_url': 'postgresql://app:%41%42@pg.invalid/a'}, {}
        )
        self.assertIn('%41%42', enc_short_secrets)
        self.assertIn('AB', enc_short_secrets)
        self.assertEqual(sm._format_compose_up_stderr(b'error: %41%42\n', secrets=enc_short_secrets), '')

        # Short-line 20-line tail cap without 2048-char overflow
        short_lines = '\n'.join(f'noise-line-{i:02d}' for i in range(1, 26)) + '\nfatal: short-tail-check\n'
        tail_msg = sm._format_compose_up_stderr(
            short_lines.encode('utf-8')
            + b'stale=postgresql://olduser:StaleUnknownPw@pg.invalid/db PGPASSWORD=UnknownPw2\n',
            secrets=[],
        )
        self.assertNotIn('noise-line-01', tail_msg)
        self.assertIn('noise-line-08', tail_msg)
        self.assertIn('fatal: short-tail-check', tail_msg)
        self.assertNotIn('StaleUnknownPw', tail_msg)
        self.assertNotIn('UnknownPw2', tail_msg)

        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            biz_f = write_secret(tmp / 'biz.dsn', 'postgresql://app:xyz@pg.invalid/a?sslmode=require')
            adm_f = write_secret(tmp / 'adm.dsn', 'postgresql://pgadmin:xyz@pg.invalid/postgres?sslmode=require')
            rfs_f = write_secret(tmp / 'rfs.secret', 'xyz')
            compose_doc = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24', 'ports': ['127.0.0.1:15433:5432']},
                    'redis': {'image': 'redis:8.10.1-alpine3.23', 'ports': ['127.0.0.1:16380:6379']},
                    'rustfs': {'image': 'rustfs/rustfs:1.0.7', 'ports': ['127.0.0.1:29000:9000']},
                    'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                    **upgrade_jobs("genedna/mega2:latest"),
                    'mega2': {'image': 'genedna/mega2:latest', 'network_mode': 'host'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-redis': {}, 'mega2-rustfs': {}, 'mega2-data': {}},
            }
            compose_path = tmp / 'compose.json'
            compose_path.write_text(json.dumps(compose_doc), encoding='utf-8')
            dep = tmp / 'deploy'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}
            cli_args = [
                '--non-interactive', '--mode=storage-only',
                '--set', 'deployment.project_name=alpha',
                '--set', 'deployment.platform=linux',
                '--set', 'database.mode=external',
                '--set', f'compose.file={compose_path}',
                '--secret-file', f'database.external_mega2_url={biz_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
                '--secret-file', f'secrets.rustfs_secret_key={rfs_f}',
            ]
            real_run = subprocess.run

            def fail_up(cmd, *a, **kw):
                if isinstance(cmd, (list, tuple)) and cmd[:2] == ['docker', 'compose'] and 'up' in cmd:
                    raise subprocess.CalledProcessError(1, cmd, stderr=b'connection password: xyz\n')
                return real_run(cmd, *a, **kw)

            out_app, err_app = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False), \
                    patch.object(sm.subprocess, 'run', side_effect=fail_up):
                rc = app.cli_main(cli_args, environ=env, stdout=out_app, stderr=err_app)
            self.assertEqual(rc, 2)
            self.assertNotIn('xyz', err_app.getvalue())
            err_app_doc = json.loads(err_app.getvalue())
            self.assertEqual(err_app_doc['error']['message'], 'Failed to start external PostgreSQL deployment.')
            self.assertNotIn('<', err_app_doc['error']['message'])

            out_sm = io.StringIO()
            with patch.dict(os.environ, env, clear=False), \
                    patch.object(sm.subprocess, 'run', side_effect=fail_up):
                from contextlib import redirect_stderr
                with redirect_stderr(out_sm):
                    rc_sm = sm.main(cli_args)
            self.assertEqual(rc_sm, 2)
            self.assertNotIn('xyz', out_sm.getvalue())
            err_sm_doc = json.loads(out_sm.getvalue())
            self.assertNotIn('message', err_sm_doc['error'])
            self.assertNotIn('<', out_sm.getvalue())

            # Isolated percent-encoded DSN password (demo%40word) through both CLI error paths.
            biz_enc = write_secret(tmp / 'biz_enc.dsn', 'postgresql://app:demo%40word@pg.invalid/a?sslmode=require')
            adm_enc = write_secret(tmp / 'adm_enc.dsn', 'postgresql://pgadmin:Admin%40Word9@pg.invalid/postgres?sslmode=require')
            enc_args = [
                '--non-interactive', '--mode=storage-only',
                '--set', 'deployment.project_name=gamma_enc',
                '--set', 'deployment.platform=linux',
                '--set', 'database.mode=external',
                '--set', f'compose.file={compose_path}',
                '--secret-file', f'database.external_mega2_url={biz_enc}',
                '--secret-file', f'database.external_admin_url={adm_enc}',
            ]

            def fail_up_enc(cmd, *a, **kw):
                if isinstance(cmd, (list, tuple)) and cmd[:2] == ['docker', 'compose'] and 'up' in cmd:
                    raise subprocess.CalledProcessError(1, cmd, stderr=b'connection password: demo%40word\n')
                return real_run(cmd, *a, **kw)

            out_ae, err_ae = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False), \
                    patch.object(sm.subprocess, 'run', side_effect=fail_up_enc):
                rc_ae = app.cli_main(enc_args, environ=env, stdout=out_ae, stderr=err_ae)
            self.assertEqual(rc_ae, 2)
            self.assertNotIn('demo%40word', err_ae.getvalue())
            self.assertNotIn('demo@word', err_ae.getvalue())
            self.assertIn('<redacted>', err_ae.getvalue())

            out_se = io.StringIO()
            with patch.dict(os.environ, env, clear=False), \
                    patch.object(sm.subprocess, 'run', side_effect=fail_up_enc):
                with redirect_stderr(out_se):
                    rc_se = sm.main(enc_args)
            self.assertEqual(rc_se, 2)
            self.assertNotIn('demo%40word', out_se.getvalue())
            self.assertNotIn('demo@word', out_se.getvalue())
            self.assertIn('<redacted>', out_se.getvalue())

            # Uncollected stale secret regex pinning via full CLI paths (with >=4 char secrets)
            biz_long = write_secret(tmp / 'biz_long.dsn', 'postgresql://app:LongSecret99@pg.invalid/a?sslmode=require')
            adm_long = write_secret(tmp / 'adm_long.dsn', 'postgresql://pgadmin:LongAdmin88@pg.invalid/postgres?sslmode=require')
            long_args = [
                '--non-interactive', '--mode=storage-only',
                '--set', 'deployment.project_name=beta',
                '--set', 'deployment.platform=linux',
                '--set', 'database.mode=external',
                '--set', f'compose.file={compose_path}',
                '--secret-file', f'database.external_mega2_url={biz_long}',
                '--secret-file', f'database.external_admin_url={adm_long}',
            ]
            stale_err = (
                b'stale=postgresql://olduser:StaleUnknownPw@pg.invalid/db\n'
                b'PGPASSWORD=UnknownPw2\n'
                b'fatal: container mega2 failed regex check\n'
            )

            def fail_up_stale(cmd, *a, **kw):
                if isinstance(cmd, (list, tuple)) and cmd[:2] == ['docker', 'compose'] and 'up' in cmd:
                    raise subprocess.CalledProcessError(1, cmd, stderr=stale_err)
                return real_run(cmd, *a, **kw)

            out_a2, err_a2 = io.StringIO(), io.StringIO()
            with patch.dict(os.environ, {'PATH': env['PATH']}, clear=False), \
                    patch.object(sm.subprocess, 'run', side_effect=fail_up_stale):
                rc2 = app.cli_main(long_args, environ=env, stdout=out_a2, stderr=err_a2)
            self.assertEqual(rc2, 2)
            self.assertNotIn('StaleUnknownPw', err_a2.getvalue())
            self.assertNotIn('UnknownPw2', err_a2.getvalue())
            self.assertIn('fatal: container mega2 failed regex check', err_a2.getvalue())

            out_sm2 = io.StringIO()
            with patch.dict(os.environ, env, clear=False), \
                    patch.object(sm.subprocess, 'run', side_effect=fail_up_stale):
                from contextlib import redirect_stderr
                with redirect_stderr(out_sm2):
                    rc_sm2 = sm.main(long_args)
            self.assertEqual(rc_sm2, 2)
            self.assertNotIn('StaleUnknownPw', out_sm2.getvalue())
            self.assertNotIn('UnknownPw2', out_sm2.getvalue())
            self.assertIn('fatal: container mega2 failed regex check', out_sm2.getvalue())

    def test_dl27_stock_upgrade_profile_keeps_credential_check_docker_free(self):
        for name in options_schema.ROOT_COMPOSE_NAMES:
            template = STAGE / name
            with self.subTest(template=name), patch.object(sm, 'quiet') as docker:
                values = {'compose.file': str(template)}
                self.assertFalse(sm._compose_has_mega2_migrator(values))
                docker.assert_not_called()
        stock = (STAGE / 'linux-storage-only-compose.yml').read_text(encoding='utf-8')
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'custom.yml'
            for changed in (
                stock.replace('profiles: ["upgrade"]', 'profiles: ["maintenance"]'),
                stock.replace('  mega2:\n', '  mega2:\n    profiles: ["custom"]\n', 1),
            ):
                path.write_text(changed, encoding='utf-8')
                active = {'services': {'mega2-migrator': {'image': 'example/migrate'}}}
                with patch.object(sm, 'quiet', return_value=json.dumps(active)) as docker:
                    self.assertTrue(sm._compose_has_mega2_migrator({'compose.file': str(path)}))
                    docker.assert_called_once()

    def test_dl27_r43_yaml_preview_literal_names_profiles_and_implicit_volumes(self):
        # Codex R42 P2-2 + Claude R42 P2-1 & P2-2:
        # (a) prebuilt MegaUI block YAML with website-next -> INVALID_COMPOSE_MODEL in both preview and live.
        # (b) profiled postgres / extra service sharing mega2-postgres -> dry-run falls back to compose config.
        # (c) storage-only implicit YAML website-next sharing mega2-data -> AMBIGUOUS_VOLUME_OWNERSHIP.
        # (d) storage-only implicit YAML anonymous '- /data' -> UNMANAGED_VOLUME.
        # (e) top-level volumes identity with unrelated unprefixed docker volume 'mega2-data' -> dry-run rc 0.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            web_f = write_secret(tmp / 'web.dsn', cfg['database.external_megaui_url'])

            # (a) Prebuilt MegaUI explicit block YAML with website-next instead of megaui-next
            bad_prebuilt_yml = tmp / 'prebuilt-website-next.yml'
            bad_prebuilt_yml.write_text(
                'services:\n'
                '  redis:\n'
                '    image: redis:8.10.1-alpine3.23\n'
                '  rustfs:\n'
                '    image: rustfs/rustfs:1.0.7\n'
                '  rustfs-init:\n'
                '    image: rustfs/rc:v0.1.38\n'
                '  mega2:\n'
                '    image: genedna/mega2:latest\n'
                '  megaui-collab:\n'
                '    image: genedna/megaui-collab:latest\n'
                '  website-next:\n'
                '    image: genedna/megaui:latest\n',
                encoding='utf-8',
            )
            prebuilt_vals = {
                'deployment.mode': 'megaui',
                'database.mode': 'external',
                'database.external_prebuilt': True,
                'compose.file': str(bad_prebuilt_yml),
                'database.external_admin_url': cfg['database.external_admin_url'],
                'database.external_mega2_url': cfg['database.external_mega2_url'],
                'database.external_megaui_url': cfg['database.external_megaui_url'],
            }
            with self.assertRaisesRegex(sm.Refusal, '^INVALID_COMPOSE_MODEL$'):
                sm._validate_external_mode_compose(prebuilt_vals, require_source=True, include_yaml_volumes=True)
            live_bad_model = {
                'services': {
                    'redis': {'image': 'redis:8.10.1-alpine3.23'},
                    'rustfs': {'image': 'rustfs/rustfs:1.0.7'},
                    'rustfs-init': {'image': 'rustfs/rc:v0.1.38'},
                    **upgrade_jobs("genedna/mega2:latest"),
                    'mega2': {'image': 'genedna/mega2:latest'},
                    'megaui-collab': {'image': 'genedna/megaui-collab:latest'},
                    'website-next': {'image': 'genedna/megaui:latest'},
                },
            }
            with self.assertRaisesRegex(sm.Refusal, '^INVALID_COMPOSE_MODEL$'):
                sm._validate_external_mode_compose(prebuilt_vals, model=live_bad_model)

            # (b) Profiled postgres/extra service falls back to docker compose config on dry-run
            cwd_prof = tmp / 'cwd_prof'
            cwd_prof.mkdir()
            (cwd_prof / 'linux-storage-only-compose.yml').write_text(
                'services:\n'
                '  postgres:\n'
                '    image: postgres\n'
                '    profiles:\n'
                '      - never\n'
                '    volumes:\n'
                '      - mega2-postgres:/var/lib/postgresql\n'
                '  extra:\n'
                '    image: alpine\n'
                '    profiles: ["x"]\n'
                '    volumes:\n'
                '      - mega2-postgres:/mnt\n'
                '  mega2:\n'
                '    image: example/mega2\n'
                '    volumes:\n'
                '      - mega2-postgres:/var/lib/mega2\n'
                '  redis:\n'
                '    image: redis\n'
                '  rustfs:\n'
                '    image: example/rustfs\n'
                '  rustfs-init:\n'
                '    image: example/init\n'
                'volumes:\n'
                '  mega2-postgres:\n',
                encoding='utf-8',
            )
            active_prof_json = json.dumps({
                'services': {
                    **upgrade_jobs("example/mega2"),
                    'mega2': {'image': 'example/mega2', 'volumes': [{'type': 'volume', 'source': 'mega2-postgres', 'target': '/var/lib/mega2'}]},
                    'redis': {'image': 'redis'},
                    'rustfs': {'image': 'example/rustfs'},
                    'rustfs-init': {'image': 'example/init'},
                },
                'volumes': {'mega2-postgres': {}},
            })
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                f'    if [ "$arg" = "--format" ]; then printf %s {json.dumps(active_prof_json)}; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}
            base_args = [
                '--non-interactive', '--mode=storage-only',
                '--set', 'deployment.project_name=alpha',
                '--set', 'deployment.platform=linux',
                '--set', 'database.mode=external',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            prev_c = os.getcwd()
            try:
                os.chdir(cwd_prof)
                with patch.dict(os.environ, env, clear=False):
                    sm.cli([*base_args, '--dry-run'])
                    sm.cli(base_args)
                self.assertTrue((dep / 'secrets' / 'alpha' / 'deploy-local.compose.yml').exists())
            finally:
                os.chdir(prev_c)

            # (b2) Codex R43 P2-1 + Claude R43 P2-1 & P2-2:
            # - JSON Compose with profiled mega2-migrator (disabled vs enabled across preview, --print-config, and install)
            # - JSON implicit & explicit Compose with profiled postgres (disabled vs enabled across preview and install)
            # - Explicit YAML compose.file with profiled core service and NO volumes key (pins has_profiles against D7/D15)
            from contextlib import redirect_stdout
            mig_f = write_secret(tmp / 'mig.dsn', cfg['database.external_mega2_migrator_url'])
            json_mig_doc = {
                'services': {
                    'redis': {'image': 'redis'},
                    'rustfs': {'image': 'example/rustfs'},
                    'rustfs-init': {'image': 'example/init'},
                    **upgrade_jobs("example/mega2"),
                    'mega2': {'image': 'example/mega2'},
                    'mega2-migrator': {'image': 'example/migrate', 'profiles': ['maintenance']},
                }
            }
            json_mig_disabled = {
                'services': {
                    'redis': {'image': 'redis'},
                    'rustfs': {'image': 'example/rustfs'},
                    'rustfs-init': {'image': 'example/init'},
                    **upgrade_jobs("example/mega2"),
                    'mega2': {'image': 'example/mega2'},
                }
            }
            json_mig_enabled = json_mig_doc
            json_mig_file = tmp / 'explicit-mig.json'
            json_mig_file.write_text(json.dumps(json_mig_doc), encoding='utf-8')
            dep_jm = tmp / 'dep_jm'
            env_jm = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep_jm)}

            def set_docker_compose_output(model_dict):
                payload = json.dumps(model_dict)
                (bindir / 'docker').write_text(
                    '#!/bin/sh\n'
                    'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                    'if [ "$1" = "ps" ]; then exit 0; fi\n'
                    'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                    '  for arg in "$@"; do\n'
                    '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                    f'    if [ "$arg" = "--format" ]; then printf %s {json.dumps(payload)}; exit 0; fi\n'
                    '  done\n'
                    '  exit 0\n'
                    'fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (bindir / 'docker').chmod(0o755)

            # Disabled maintenance profile: --print-config, --dry-run, and live install all succeed without migrator URL.
            set_docker_compose_output(json_mig_disabled)
            jm_args = [*base_args, '--set', f'compose.file={json_mig_file}']
            with patch.dict(os.environ, env_jm, clear=False), redirect_stdout(io.StringIO()):
                sm.cli([*jm_args, '--print-config'])
                sm.cli([*jm_args, '--dry-run'])
                sm.cli(jm_args)
            self.assertTrue((dep_jm / 'secrets' / 'alpha' / 'deploy-local.compose.yml').exists())

            # Enabled maintenance profile: missing migrator URL refuses on --print-config, --dry-run, and live install;
            # supplying migrator URL succeeds on both --dry-run and live install.
            set_docker_compose_output(json_mig_enabled)
            dep_jm_en = tmp / 'dep_jm_en'
            env_jm_en = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep_jm_en)}
            with patch.dict(os.environ, env_jm_en, clear=False):
                for extra_flag in (['--print-config'], ['--dry-run'], []):
                    with self.subTest(json_mig_enabled=extra_flag), \
                            self.assertRaisesRegex(sm.Refusal, '^EXTERNAL_PG_MISSING_MEGA2_MIGRATOR_URL$'):
                        sm.cli([*jm_args, *extra_flag])
                jm_ok_args = [*jm_args, '--secret-file', f'database.external_mega2_migrator_url={mig_f}']
                with redirect_stdout(io.StringIO()):
                    sm.cli([*jm_ok_args, '--dry-run'])
                    sm.cli(jm_ok_args)
                self.assertTrue((dep_jm_en / 'secrets' / 'alpha' / 'deploy-local.compose.yml').exists())

            # JSON implicit & explicit Compose with profiled postgres sharing mega2-postgres (disabled vs enabled).
            json_prof_pg_doc = {
                'services': {
                    'postgres': {'image': 'postgres', 'profiles': ['never'], 'volumes': ['mega2-postgres:/var/lib/postgresql']},
                    **upgrade_jobs("example/mega2"),
                    'mega2': {'image': 'example/mega2', 'volumes': ['mega2-postgres:/var/lib/mega2']},
                    'redis': {'image': 'redis'},
                    'rustfs': {'image': 'example/rustfs'},
                    'rustfs-init': {'image': 'example/init'},
                },
                'volumes': {'mega2-postgres': {}},
            }
            cwd_jprof = tmp / 'cwd_jprof'
            cwd_jprof.mkdir()
            (cwd_jprof / 'linux-storage-only-compose.yml').write_text(json.dumps(json_prof_pg_doc), encoding='utf-8')
            explicit_jprof = tmp / 'explicit-prof-pg.json'
            explicit_jprof.write_text(json.dumps(json_prof_pg_doc), encoding='utf-8')

            set_docker_compose_output(active_prof_json if isinstance(active_prof_json, dict) else json.loads(active_prof_json))
            os.chdir(cwd_jprof)
            try:
                for label, extra_f in (('implicit_json', []), ('explicit_json', ['--set', f'compose.file={explicit_jprof}'])):
                    dep_jp = tmp / f'dep_jp_{label}'
                    env_jp = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep_jp)}
                    with self.subTest(json_profile_pg=label), \
                            patch.dict(os.environ, env_jp, clear=False), \
                            redirect_stdout(io.StringIO()):
                        sm.cli([*base_args, *extra_f, '--dry-run'])
                        sm.cli([*base_args, *extra_f])
                    self.assertTrue((dep_jp / 'secrets' / 'alpha' / 'deploy-local.compose.yml').exists())
            finally:
                os.chdir(prev_c)

            # Explicit YAML compose.file with profiled core service and NO volumes key (pins has_profiles).
            prof_novol_yml = tmp / 'prof-novol.yml'
            prof_novol_yml.write_text(
                'services:\n'
                '  redis:\n'
                '    image: redis\n'
                '  rustfs:\n'
                '    image: example/rustfs\n'
                '  rustfs-init:\n'
                '    image: example/init\n'
                '  mega2:\n'
                '    image: example/mega2\n'
                '    profiles: ["never"]\n',
                encoding='utf-8',
            )
            set_docker_compose_output({
                'services': {
                    'redis': {'image': 'redis'},
                    'rustfs': {'image': 'example/rustfs'},
                    'rustfs-init': {'image': 'example/init'},
                }
            })
            dep_pnv = tmp / 'dep_pnv'
            env_pnv = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep_pnv)}
            pnv_args = [*base_args, '--set', f'compose.file={prof_novol_yml}']
            with patch.dict(os.environ, env_pnv, clear=False):
                for pnv_extra in (['--dry-run'], []):
                    with self.subTest(prof_novol=pnv_extra), \
                            self.assertRaisesRegex(sm.Refusal, '^INVALID_COMPOSE_MODEL$'):
                        sm.cli([*pnv_args, *pnv_extra])

            # (c) storage-only implicit YAML website-next sharing mega2-data -> AMBIGUOUS_VOLUME_OWNERSHIP
            cwd_wshare = tmp / 'cwd_wshare'
            cwd_wshare.mkdir()
            (cwd_wshare / 'linux-storage-only-compose.yml').write_text(
                'services:\n'
                '  postgres:\n'
                '    image: postgres\n'
                '  mega2:\n'
                '    image: example/mega2\n'
                '    volumes:\n'
                '      - mega2-data:/var/lib/mega2\n'
                '  website-next:\n'
                '    image: example/web\n'
                '    volumes:\n'
                '      - mega2-data:/data\n'
                '  redis:\n'
                '    image: redis\n'
                '  rustfs:\n'
                '    image: example/rustfs\n'
                '  rustfs-init:\n'
                '    image: example/init\n'
                'volumes:\n'
                '  mega2-data:\n',
                encoding='utf-8',
            )
            os.chdir(cwd_wshare)
            try:
                with patch.dict(os.environ, env, clear=False), \
                        self.assertRaisesRegex(sm.Refusal, '^AMBIGUOUS_VOLUME_OWNERSHIP:'):
                    sm.cli([*base_args, '--dry-run'])
            finally:
                os.chdir(prev_c)

            # (d) storage-only implicit YAML anonymous '- /data' -> UNMANAGED_VOLUME
            cwd_anon = tmp / 'cwd_anon'
            cwd_anon.mkdir()
            (cwd_anon / 'linux-storage-only-compose.yml').write_text(
                'services:\n'
                '  postgres:\n'
                '    image: postgres\n'
                '  mega2:\n'
                '    image: example/mega2\n'
                '    volumes:\n'
                '      - /data\n'
                '  redis:\n'
                '    image: redis\n'
                '  rustfs:\n'
                '    image: example/rustfs\n'
                '  rustfs-init:\n'
                '    image: example/init\n',
                encoding='utf-8',
            )
            anon_json = json.dumps({
                'services': {
                    'postgres': {'image': 'postgres'},
                    **upgrade_jobs("example/mega2"),
                    'mega2': {'image': 'example/mega2', 'volumes': [{'type': 'volume', 'target': '/data'}]},
                    'redis': {'image': 'redis'},
                    'rustfs': {'image': 'example/rustfs'},
                    'rustfs-init': {'image': 'example/init'},
                },
            })
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                f'    if [ "$arg" = "--format" ]; then printf %s {json.dumps(anon_json)}; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            dep_anon = tmp / 'dep_anon'
            env_anon = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep_anon)}
            os.chdir(cwd_anon)
            try:
                with patch.dict(os.environ, env_anon, clear=False), \
                        self.assertRaisesRegex(sm.Refusal, '^UNMANAGED_VOLUME$'):
                    sm.cli([*base_args, '--dry-run'])
            finally:
                os.chdir(prev_c)

            # (e) top-level volumes identity with unrelated unprefixed docker volume 'mega2-data' -> dry-run rc 0
            cwd_topv = tmp / 'cwd_topv'
            cwd_topv.mkdir()
            (cwd_topv / 'linux-storage-only-compose.yml').write_text(
                'services:\n'
                '  postgres:\n'
                '    image: postgres\n'
                '  mega2:\n'
                '    image: example/mega2\n'
                '    volumes:\n'
                '      - mega2-data:/var/lib/mega2\n'
                '  redis:\n'
                '    image: redis\n'
                '  rustfs:\n'
                '    image: example/rustfs\n'
                '  rustfs-init:\n'
                '    image: example/init\n'
                'volumes:\n'
                '  mega2-data:\n',
                encoding='utf-8',
            )
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then\n'
                '  case "$*" in\n'
                '    *--filter*) exit 0 ;;\n'
                '    *) echo "mega2-data"; exit 0 ;;\n'
                '  esac\n'
                'fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  exit 99\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            dep_topv = tmp / 'dep_topv'
            env_topv = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep_topv)}
            topv_args = [
                '--non-interactive', '--mode=storage-only',
                '--set', 'deployment.project_name=alpha',
                '--set', 'deployment.platform=linux',
                '--set', 'database.mode=external',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            os.chdir(cwd_topv)
            try:
                out_tv, err_tv = io.StringIO(), io.StringIO()
                with patch.dict(os.environ, {'PATH': env_topv['PATH']}, clear=False):
                    rc_tv = app.cli_main([*topv_args, '--dry-run'], environ=env_topv, stdout=out_tv, stderr=err_tv)
                self.assertEqual(rc_tv, 0, err_tv.getvalue())
            finally:
                os.chdir(prev_c)

    def test_dl27_r45_yaml_host_network_ports_override_parity_with_json(self):
        # Codex R44 P2-1: YAML preview shortcut must not strip network_mode: host before Linux port override validation.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql')
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            resolved_model = {
                'services': {
                    'redis': {'image': 'redis'},
                    'rustfs': {'image': 'rustfs/rustfs'},
                    'rustfs-init': {'image': 'rustfs/rc'},
                    'mega2': {
                        'image': 'genedna/mega2',
                        'network_mode': 'host',
                        'command': ['service', 'http', '--host', '127.0.0.1', '-p', '9000'],
                    },
                }
            }
            yaml_path = tmp / 'host-net.yml'
            yaml_path.write_text(
                'services:\n'
                '  redis:\n'
                '    image: redis\n'
                '  rustfs:\n'
                '    image: rustfs/rustfs\n'
                '  rustfs-init:\n'
                '    image: rustfs/rc\n'
                '  mega2:\n'
                '    image: genedna/mega2\n'
                '    network_mode: host\n'
                '    command: ["service", "http", "--host", "127.0.0.1", "-p", "9000"]\n',
                encoding='utf-8',
            )
            json_path = tmp / 'host-net.json'
            json_path.write_text(json.dumps(resolved_model), encoding='utf-8')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                f'    if [ "$arg" = "--format" ]; then cat "{json_path}"; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}
            outputs = {}
            for kind, cpath in (('yaml', yaml_path), ('json', json_path)):
                out, err = io.StringIO(), io.StringIO()
                with patch.dict(os.environ, env, clear=False):
                    rc = app.cli_main([
                        '--non-interactive', '--mode', 'storage-only',
                        '--set', 'deployment.project_name=alpha',
                        '--set', 'database.mode=external',
                        '--set', 'deployment.platform=linux',
                        '--set', 'ports.redis=16381',
                        '--set', f'compose.file={cpath}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                        '--dry-run',
                    ], environ=env, stdout=out, stderr=err)
                self.assertEqual(rc, 0, (kind, err.getvalue()))
                outputs[kind] = json.loads(out.getvalue())
            self.assertEqual(outputs['yaml']['values']['ports.redis'], 16381)
            outputs['yaml']['values']['compose.file'] = outputs['json']['values']['compose.file']
            self.assertEqual(outputs['yaml'], outputs['json'])

    def test_dl27_r45_zero_replica_migrator_and_mandatory_service_handling(self):
        # Codex R44 P2-2: disabled mega2-migrator (scale: 0 or deploy.replicas: 0) must not require
        # or probe external_mega2_migrator_url; disabled mandatory services must fail INVALID_COMPOSE_MODEL.
        from deploy_local.py import compose_gen

        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            docker_cfg = tmp / 'docker-cfg.json'
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                f'    if [ "$arg" = "--format" ]; then cat "{docker_cfg}"; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}

            for variant, mig_spec in (
                ('scale_zero', {'image': 'mega2-migrator:1', 'scale': 0}),
                ('deploy_replicas_zero', {'image': 'mega2-migrator:1', 'deploy': {'replicas': 0}}),
            ):
                with self.subTest(variant=variant):
                    model = {
                        'services': {
                            'postgres': {'image': 'postgres:18.7-alpine3.24'},
                            'redis': {'image': 'redis:8'},
                            'rustfs': {'image': 'rustfs:1'},
                            'rustfs-init': {'image': 'rustfs:1'},
                            **upgrade_jobs(),
                            'mega2': {'image': 'mega2:1'},
                            'mega2-migrator': mig_spec,
                        },
                        'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
                    }
                    cjson = tmp / f'mig-{variant}.json'
                    cjson.write_text(json.dumps(model), encoding='utf-8')
                    docker_cfg.write_text(json.dumps(model), encoding='utf-8')
                    common = [
                        '--non-interactive', '-p', f'p_{variant}', '--deploy-dir', str(dep),
                        '--mode', 'storage-only',
                        '--set', 'database.mode=external',
                        '--set', f'compose.file={cjson}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                    ]
                    with patch.dict(os.environ, env, clear=False):
                        for flag in (['--print-config'], ['--dry-run'], []):
                            with patch('sys.stdout', new_callable=io.StringIO):
                                sm.cli([*common, *flag])
                    self.assertFalse((dep / 'secrets' / f'p_{variant}' / 'mega2-migrator.env').exists())

                    # Also verify YAML template with scale: 0 / deploy.replicas: 0 falls through to JSON and passes.
                    cyml = tmp / f'mig-{variant}.yml'
                    cyml.write_text(
                        'services:\n'
                        '  redis:\n    image: redis:8\n'
                        '  rustfs:\n    image: rustfs:1\n'
                        '  rustfs-init:\n    image: rustfs:1\n'
                        '  mega2:\n    image: mega2:1\n'
                        '  mega2-migrator:\n    image: mega2-migrator:1\n'
                        + ('    scale: 0\n' if variant == 'scale_zero' else '    deploy:\n      replicas: 0\n'),
                        encoding='utf-8',
                    )
                    with patch.dict(os.environ, env, clear=False):
                        out_y, err_y = io.StringIO(), io.StringIO()
                        rc_y = app.cli_main([
                            '--non-interactive', '--mode', 'storage-only', '--dry-run',
                            '--set', f'deployment.project_name=py_{variant}',
                            '--set', 'database.mode=external',
                            '--set', f'compose.file={cyml}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ], environ=env, stdout=out_y, stderr=err_y)
                        self.assertEqual(rc_y, 0, err_y.getvalue())

            # Disabled mandatory service mega2 (scale: 0 and deploy.replicas: 0) must be rejected.
            for bad_variant, m2_spec in (
                ('scale_zero', {'image': 'mega2:1', 'scale': 0}),
                ('deploy_replicas_zero', {'image': 'mega2:1', 'deploy': {'replicas': 0}}),
            ):
                with self.subTest(bad_mandatory=bad_variant):
                    bad_model = {
                        'services': {
                            'redis': {'image': 'redis:8'},
                            'rustfs': {'image': 'rustfs:1'},
                            'rustfs-init': {'image': 'rustfs:1'},
                            'mega2': m2_spec,
                        }
                    }
                    with self.assertRaisesRegex(sm.Refusal, '^INVALID_COMPOSE_MODEL$'):
                        compose_gen.validate_mode_services(bad_model, 'storage-only', external=True)
                    bad_json = tmp / f'bad-m2-{bad_variant}.json'
                    bad_json.write_text(json.dumps(bad_model), encoding='utf-8')
                    docker_cfg.write_text(json.dumps(bad_model), encoding='utf-8')
                    with patch.dict(os.environ, env, clear=False):
                        out_b, err_b = io.StringIO(), io.StringIO()
                        rc_b = app.cli_main([
                            '--non-interactive', '--mode', 'storage-only', '--dry-run',
                            '--set', f'deployment.project_name=bad_{bad_variant}',
                            '--set', 'database.mode=external',
                            '--set', f'compose.file={bad_json}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ], environ=env, stdout=out_b, stderr=err_b)
                        self.assertEqual(rc_b, 2)
                        self.assertEqual(json.loads(err_b.getvalue())['error']['code'], 'INVALID_COMPOSE_MODEL')

    def test_dl27_r45_external_allows_redis_and_mega2_config_tls_binds_like_dl07(self):
        # Claude R44 P2-1: external mode enforces the same DATA_MOUNT_SERVICES prefix filter as DL-07,
        # allowing populated :ro config/TLS binds on redis (/usr/local/etc/redis/redis.conf) and mega2 (/etc/mega-tls).
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            redis_cfg_dir = tmp / 'redis-cfg'
            redis_cfg_dir.mkdir(mode=0o700)
            (redis_cfg_dir / 'redis.conf').write_text('save ""\n', encoding='utf-8')
            tls_dir = tmp / 'mega-tls'
            tls_dir.mkdir(mode=0o700)
            (tls_dir / 'ca.crt').write_text('CERT\n', encoding='utf-8')
            model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {
                        'image': 'redis:8',
                        'volumes': [{'type': 'bind', 'source': str(redis_cfg_dir / 'redis.conf'), 'target': '/usr/local/etc/redis/redis.conf', 'read_only': True}],
                    },
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'volumes': [{'type': 'bind', 'source': str(tls_dir), 'target': '/etc/mega-tls', 'read_only': True}],
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            cjson = tmp / 'cfg-binds.json'
            cjson.write_text(json.dumps(model), encoding='utf-8')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                f'    if [ "$arg" = "--format" ]; then cat "{cjson}"; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            self.assertFalse(sm.retained_mounts(model, {'database.mode': 'external'}))
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}
            with patch.dict(os.environ, env, clear=False):
                out_d, err_d = io.StringIO(), io.StringIO()
                rc_d = app.cli_main([
                    '--non-interactive', '--mode', 'storage-only', '--dry-run',
                    '--set', 'deployment.project_name=cfgok',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={cjson}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], environ=env, stdout=out_d, stderr=err_d)
                self.assertEqual(rc_d, 0, err_d.getvalue())
                out_i, err_i = io.StringIO(), io.StringIO()
                rc_i = app.cli_main([
                    '--non-interactive', '--mode', 'storage-only',
                    '--set', 'deployment.project_name=cfgok',
                    '--set', 'database.mode=external',
                    '--set', f'compose.file={cjson}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], environ=env, stdout=out_i, stderr=err_i)
                self.assertEqual(rc_i, 0, err_i.getvalue())

    def test_dl27_r45_app_dry_run_retained_external_megaui_distinct_identities(self):
        # Claude R44 P2-2: pins app.py:3565 validate_dsns=not is_external on retained external megaui dry-run.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                    'megaui-collab': {'image': 'collab:1'},
                    'megaui-next': {'image': 'megaui:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            cjson = tmp / 'ext-megaui.json'
            cjson.write_text(json.dumps(model), encoding='utf-8')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                f'    if [ "$arg" = "--format" ]; then cat "{cjson}"; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            web_f = write_secret(tmp / 'web.dsn', cfg['database.external_megaui_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}
            common = [
                '--non-interactive', '--mode', 'megaui',
                '--set', 'deployment.project_name=extui',
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=true',
                '--set', f'compose.file={cjson}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_megaui_url={web_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            with patch.dict(os.environ, env, clear=False):
                out_i, err_i = io.StringIO(), io.StringIO()
                rc_i = app.cli_main(common, environ=env, stdout=out_i, stderr=err_i)
                self.assertEqual(rc_i, 0, err_i.getvalue())
                out_d, err_d = io.StringIO(), io.StringIO()
                rc_d = app.cli_main([*common, '--dry-run'], environ=env, stdout=out_d, stderr=err_d)
                self.assertEqual(rc_d, 0, err_d.getvalue())

    def test_dl27_r45_stderr_redacts_percent_encoded_password_from_env_full_only(self):
        # Claude R44 P2-3: raw percent-encoded password present ONLY in env_full (not values) must still be redacted.
        collected = sm._collect_compose_up_secrets(
            {},
            {'mega2': {'MEGA_DATABASE__DB_URL': 'postgresql://app:p%40ssw0rdXYZ@db.example:5432/mega2'}},
        )
        self.assertIn('p%40ssw0rdXYZ', collected)
        self.assertIn('p@ssw0rdXYZ', collected)
        redacted = sm._format_compose_up_stderr(
            b'FATAL: password authentication failed for user "app": invalid password "p%40ssw0rdXYZ"\n',
            secrets=collected,
        )
        self.assertNotIn('p%40ssw0rdXYZ', redacted)
        self.assertIn('<redacted>', redacted)

    def test_dl27_r46_project_switch_resets_deployment_mode_and_protects_retained_megaui(self):
        # Codex R45 P1: project mismatch resets saved deployment.mode in both directions, and
        # reprovisioning retained external MegaUI alpha omitting deployment.mode never retires website
        # files or removes website containers while explicit downgrade still works.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            rm_log = tmp / 'docker-rm.log'
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            megaui_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                    'megaui-collab': {'image': 'collab:1'},
                    'megaui-next': {'image': 'megaui:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            storage_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            megaui_json = tmp / 'megaui.json'
            storage_json = tmp / 'storage.json'
            megaui_json.write_text(json.dumps(megaui_model), encoding='utf-8')
            storage_json.write_text(json.dumps(storage_model), encoding='utf-8')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then\n'
                '  for a in "$@"; do\n'
                '    case "$a" in label=com.docker.compose.service=megaui-next) echo "cid-web"; exit 0 ;; esac\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'if [ "$1" = "rm" ]; then printf "%s\\n" "$*" >> "' + str(rm_log) + '"; exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                '    if [ "$arg" = "--format" ]; then cat "$farg"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)

            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            web_f = write_secret(tmp / 'web.dsn', cfg['database.external_megaui_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])

            # 1. External DB project switching resets deployment.mode; local DB mode preserves saved deployment.mode.
            for beta_mode in ('storage-only', 'megaui'):
                with self.subTest(ext_beta_mode=beta_mode):
                    beta_state_path = tmp / f'beta-ext-{beta_mode}.json'
                    beta_st = options_schema.load_state(
                        environ=env,
                        cli_values={
                            'deployment.project_name': 'beta',
                            'deployment.mode': beta_mode,
                            'deployment.deploy_dir': str(dep),
                            'database.mode': 'external',
                        },
                        require_external_secrets=False,
                    )
                    config_loader.save_explicit_state(beta_st, beta_state_path, environ=env)
                    resolved = config_loader.load_state(
                        saved_path=beta_state_path,
                        environ=env,
                        cli_ops=[('set', 'deployment.project_name=alpha'), ('set', 'database.mode=external')],
                        require_external_secrets=False,
                    )
                    self.assertEqual(resolved['values']['deployment.mode'], 'megaui')
                    self.assertEqual(resolved['provenance']['deployment.mode'], 'default')

            local_beta_path = tmp / 'beta-local-storage.json'
            local_beta_st = options_schema.load_state(
                environ=env,
                cli_values={
                    'deployment.project_name': 'beta',
                    'deployment.mode': 'storage-only',
                    'deployment.deploy_dir': str(dep),
                },
            )
            config_loader.save_explicit_state(local_beta_st, local_beta_path, environ=env)
            resolved_local = config_loader.load_state(
                saved_path=local_beta_path,
                environ=env,
                cli_ops=[('set', 'deployment.project_name=alpha')],
            )
            self.assertEqual(resolved_local['values']['deployment.mode'], 'storage-only')
            self.assertEqual(resolved_local['provenance']['deployment.mode'], 'saved')

            # Claude R50 P2-3: single-operand project switches (saved local + CLI external, and saved external + CLI local).
            resolved_one_op_ext = config_loader.load_state(
                saved_path=local_beta_path,
                environ=env,
                cli_ops=[('set', 'deployment.project_name=alpha'), ('set', 'database.mode=external')],
                require_external_secrets=False,
            )
            self.assertEqual(resolved_one_op_ext['values']['deployment.mode'], 'megaui')
            self.assertEqual(resolved_one_op_ext['provenance']['deployment.mode'], 'default')

            ext_beta_storage_path = tmp / 'beta-ext-storage-only.json'
            resolved_one_op_loc = config_loader.load_state(
                saved_path=ext_beta_storage_path,
                environ=env,
                cli_ops=[('set', 'deployment.project_name=alpha'), ('set', 'database.mode=local')],
            )
            self.assertEqual(resolved_one_op_loc['values']['deployment.mode'], 'megaui')
            self.assertEqual(resolved_one_op_loc['provenance']['deployment.mode'], 'default')

            # 2. Install retained external MegaUI alpha, then switch deploy-state.json owner to beta[storage-only].
            with patch.dict(os.environ, env, clear=False):
                out_a, err_a = io.StringIO(), io.StringIO()
                rc_a = app.cli_main([
                    '--non-interactive', '--mode', 'megaui',
                    '--set', 'deployment.project_name=alpha',
                    '--set', 'database.mode=external',
                    '--set', 'database.external_prebuilt=true',
                    '--set', f'compose.file={megaui_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_megaui_url={web_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], environ=env, stdout=out_a, stderr=err_a)
                self.assertEqual(rc_a, 0, err_a.getvalue())
                alpha_root = dep / 'secrets' / 'alpha'
                self.assertTrue((alpha_root / 'megaui-next.env').is_file())
                self.assertTrue((alpha_root / 'megaui-collab.env').is_file())

                beta_state_path = dep / 'deploy-state.json'
                beta_st = options_schema.load_state(
                    environ=env,
                    cli_values={
                        'deployment.project_name': 'beta',
                        'deployment.mode': 'storage-only',
                        'deployment.deploy_dir': str(dep),
                        'database.mode': 'external',
                    },
                    require_external_secrets=False,
                )
                config_loader.save_explicit_state(beta_st, beta_state_path, environ=env)
                beta_bytes_before = beta_state_path.read_bytes()

                # Reprovision alpha omitting deployment.mode -> resolves megaui, retires zero website files, removes zero containers.
                out_r, err_r = io.StringIO(), io.StringIO()
                rc_r = app.cli_main([
                    '--non-interactive',
                    '--set', 'deployment.project_name=alpha',
                    '--set', 'database.mode=external',
                    '--set', 'database.external_prebuilt=true',
                    '--set', f'compose.file={megaui_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_megaui_url={web_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], environ=env, stdout=out_r, stderr=err_r)
                self.assertEqual(rc_r, 0, err_r.getvalue())
                self.assertTrue((alpha_root / 'megaui-next.env').is_file())
                self.assertTrue((alpha_root / 'megaui-collab.env').is_file())
                self.assertFalse(rm_log.exists())
                self.assertEqual(beta_state_path.read_bytes(), beta_bytes_before)

                # Defense-in-depth: implicit storage-only state passed directly refuses without retiring files or containers.
                implicit_st = config_loader.load_state(
                    environ=env,
                    cli_ops=[
                        ('cli_flag', ('deployment.non_interactive', True)),
                        ('set', 'deployment.project_name=alpha'),
                        ('set', 'database.mode=external'),
                        ('set', 'database.external_prebuilt=true'),
                        ('set', f'compose.file={storage_json}'),
                        ('secret-file', f'database.external_mega2_url={app_f}'),
                        ('secret-file', f'database.external_admin_url={adm_f}'),
                    ],
                )
                implicit_st['values']['deployment.mode'] = 'storage-only'
                implicit_st['provenance']['deployment.mode'] = 'default'
                with self.assertRaises(sm.Refusal) as caught_imp:
                    sm.install_external_from_state(implicit_st, environ=env)
                self.assertEqual(caught_imp.exception.code, 'STACK_MODE_MISMATCH')
                self.assertTrue((alpha_root / 'megaui-next.env').is_file())
                self.assertFalse(rm_log.exists())

                # Explicit downgrade (--mode storage-only) still retires website files and removes website containers as tested.
                out_d, err_d = io.StringIO(), io.StringIO()
                rc_d = app.cli_main([
                    '--non-interactive', '--mode', 'storage-only',
                    '--set', 'deployment.project_name=alpha',
                    '--set', 'database.mode=external',
                    '--set', 'database.external_prebuilt=true',
                    '--set', f'compose.file={storage_json}',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                ], environ=env, stdout=out_d, stderr=err_d)
                self.assertEqual(rc_d, 0, err_d.getvalue())
                self.assertFalse((alpha_root / 'megaui-next.env').exists())
                self.assertIn('cid-web', rm_log.read_text(encoding='utf-8'))

    def test_dl27_r46_standalone_secrets_mgr_host_network_parity_and_invalid_replica_config(self):
        # Claude R45 P2-1 (kills V10) and P2-2 (kills V16/V17/V18):
        # 1. Standalone sm.main --dry-run on host-network YAML vs JSON matches identically.
        # 2. Standalone sm.main on conflicting replica specs fails rc=2 with INVALID_CONFIG + message.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql', rotation_auth=True)
            resolved_model = {
                'services': {
                    'redis': {'image': 'redis'},
                    'rustfs': {'image': 'rustfs/rustfs'},
                    'rustfs-init': {'image': 'rustfs/rc'},
                    **upgrade_jobs("genedna/mega2"),
                    'mega2': {
                        'image': 'genedna/mega2',
                        'network_mode': 'host',
                        'command': ['service', 'http', '--host', '127.0.0.1', '-p', '9000'],
                    },
                }
            }
            yaml_path = tmp / 'host-net.yml'
            yaml_path.write_text(
                'services:\n'
                '  redis:\n'
                '    image: redis\n'
                '  rustfs:\n'
                '    image: rustfs/rustfs\n'
                '  rustfs-init:\n'
                '    image: rustfs/rc\n'
                '  mega2:\n'
                '    image: genedna/mega2\n'
                '    network_mode: host\n'
                '    command: ["service", "http", "--host", "127.0.0.1", "-p", "9000"]\n',
                encoding='utf-8',
            )
            json_path = tmp / 'host-net.json'
            json_path.write_text(json.dumps(resolved_model), encoding='utf-8')
            docker_cfg = tmp / 'active.json'
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  prev=""; farg=""\n'
                '  for arg in "$@"; do\n'
                '    if [ "$prev" = "-f" ]; then farg="$arg"; fi\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                f'    if [ "$arg" = "--format" ]; then cat "{docker_cfg}"; exit 0; fi\n'
                '    prev="$arg"\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}

            docker_cfg.write_text(json.dumps(resolved_model), encoding='utf-8')
            outputs = {}
            for kind, cpath in (('yaml', yaml_path), ('json', json_path)):
                out, err = io.StringIO(), io.StringIO()
                with patch.dict(os.environ, env, clear=False), \
                        patch('sys.stdout', out), patch('sys.stderr', err):
                    rc = sm.main([
                        '--non-interactive', '--mode', 'storage-only',
                        '-p', 'smhost',
                        '--set', 'database.mode=external',
                        '--set', 'deployment.platform=linux',
                        '--set', 'ports.redis=16381',
                        '--set', f'compose.file={cpath}',
                        '--secret-file', f'database.external_mega2_url={app_f}',
                        '--secret-file', f'database.external_admin_url={adm_f}',
                        '--dry-run',
                    ])
                self.assertEqual(rc, 0, (kind, err.getvalue()))
                outputs[kind] = json.loads(out.getvalue())
            outputs['yaml']['values']['compose.file'] = outputs['json']['values']['compose.file']
            self.assertEqual(outputs['yaml'], outputs['json'])

            # Conflicting replicas on mandatory service 'mega2' and optional 'mega2-migrator', dry-run & real install.
            for target_svc in ('mega2', 'mega2-migrator'):
                bad_model = {
                    'services': {
                        'redis': {'image': 'redis'},
                        'rustfs': {'image': 'rustfs/rustfs'},
                        'rustfs-init': {'image': 'rustfs/rc'},
                        **upgrade_jobs("genedna/mega2"),
                        'mega2': {'image': 'genedna/mega2'},
                    }
                }
                bad_model['services'][target_svc] = {
                    'image': 'genedna/mega2',
                    'scale': 0,
                    'deploy': {'replicas': 1},
                }
                bad_json = tmp / f'bad-{target_svc}.json'
                bad_json.write_text(json.dumps(bad_model), encoding='utf-8')
                docker_cfg.write_text(json.dumps(bad_model), encoding='utf-8')
                for is_dry in (True, False):
                    with self.subTest(service=target_svc, dry_run=is_dry):
                        args = [
                            '--non-interactive', '--mode', 'storage-only',
                            '-p', f'bad-{target_svc}-{int(is_dry)}',
                            '--set', 'database.mode=external',
                            '--set', f'compose.file={bad_json}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ]
                        if is_dry:
                            args.append('--dry-run')
                        out_b, err_b = io.StringIO(), io.StringIO()
                        with patch.dict(os.environ, env, clear=False), \
                                patch('sys.stdout', out_b), patch('sys.stderr', err_b):
                            rc_b = sm.main(args)
                        self.assertEqual(rc_b, 2, err_b.getvalue())
                        err_doc = json.loads(err_b.getvalue())['error']
                        self.assertEqual(err_doc['code'], 'INVALID_CONFIG')
                        self.assertTrue(err_doc.get('message'))
                        self.assertIn(target_svc, err_doc['message'])

    def test_dl27_r47_external_dry_run_rejects_unsupported_rustfs_init_entrypoint(self):
        # Codex R46 P2-2: external --dry-run (both app.cli_main and sm.cli) must reject
        # unrecognized rustfs-init.entrypoint with UNSUPPORTED_RUSTFS_INIT_ENTRYPOINT identically to live install,
        # for both JSON and YAML compose inputs, leaving zero files written.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql')
            bad_model = {
                'services': {
                    'postgres': {'image': 'postgres:18', 'environment': {'POSTGRES_PASSWORD': 'mega2_local_password'}},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1', 'environment': {'RUSTFS_ACCESS_KEY': 'ak', 'RUSTFS_SECRET_KEY': 'sk'}},
                    'rustfs-init': {'image': 'rustfs:1', 'entrypoint': ['/bin/true']},
                    **upgrade_jobs(),
                    'mega2': {
                        'image': 'mega2:1',
                        'depends_on': {'postgres': {}, 'redis': {}},
                        'environment': {'MEGA_DATABASE__DB_URL': 'postgres://mega2:mega2_local_password@postgres:5432/mega2'},
                    },
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}},
            }
            bad_json = tmp / 'bad-entrypoint.json'
            bad_json.write_text(json.dumps(bad_model), encoding='utf-8')
            bad_yaml = tmp / 'bad-entrypoint.yml'
            bad_yaml.write_text(
                'services:\n'
                '  postgres:\n'
                '    image: postgres:18\n'
                '  redis:\n'
                '    image: redis:8\n'
                '  rustfs:\n'
                '    image: rustfs:1\n'
                '  rustfs-init:\n'
                '    image: rustfs:1\n'
                '    entrypoint: ["/bin/true"]\n'
                '  mega2:\n'
                '    image: mega2:1\n',
                encoding='utf-8',
            )
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                f'    if [ "$arg" = "--format" ]; then cat "{bad_json}"; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}
            for kind, cpath in (('json', bad_json), ('yaml', bad_yaml)):
                for is_dry in (True, False):
                    with self.subTest(kind=kind, dry_run=is_dry):
                        proj = f'badep-{kind}-{int(is_dry)}'
                        common = [
                            '--non-interactive', '--mode', 'storage-only',
                            '--set', f'deployment.project_name={proj}',
                            '--set', 'database.mode=external',
                            '--set', f'compose.file={cpath}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ]
                        args = [*common, '--dry-run'] if is_dry else common
                        out_a, err_a = io.StringIO(), io.StringIO()
                        with patch.dict(os.environ, env, clear=False):
                            rc_a = app.cli_main(args, environ=env, stdout=out_a, stderr=err_a)
                        self.assertEqual(rc_a, 2, (kind, is_dry, err_a.getvalue()))
                        self.assertEqual(json.loads(err_a.getvalue())['error']['code'], 'UNSUPPORTED_RUSTFS_INIT_ENTRYPOINT')
                        with patch.dict(os.environ, env, clear=False), \
                                self.assertRaisesRegex(sm.Refusal, r'^UNSUPPORTED_RUSTFS_INIT_ENTRYPOINT\b'):
                            sm.cli(args)
                        proj_root = dep / 'secrets' / proj
                        if is_dry:
                            self.assertFalse(proj_root.exists())
                        else:
                            self.assertFalse((proj_root / 'deploy-local.compose.yml').exists())
                            self.assertEqual(list(proj_root.glob('*.env')), [])

    def test_dl27_r48_print_config_with_regenerate_enforces_external_validation_and_wipe_allows_saved_external(self):
        # Codex R47 P2-1: --print-config (plain and --dry-run) with --regenerate-secrets on a fresh external
        # project must still enforce EXTERNAL_PG_MISSING_ADMIN_URL / external_plan validation.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            fresh_home = tmp / 'fresh-home'
            fresh_home.mkdir(mode=0o700)
            fresh_dep = tmp / 'fresh-dep'
            fresh_env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(fresh_home), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(fresh_dep)}

            for export_flags in (
                ['--regenerate-secrets', '--print-config'],
                ['--regenerate-secrets', '--dry-run', '--print-config'],
                ['--print-config'],
            ):
                with self.subTest(export_flags=export_flags):
                    out_e, err_e = io.StringIO(), io.StringIO()
                    rc_e = app.cli_main(
                        ['--non-interactive', '--mode', 'storage-only', '--set', 'database.mode=external', *export_flags],
                        environ=fresh_env,
                        stdout=out_e,
                        stderr=err_e,
                    )
                    self.assertEqual(rc_e, 2, (export_flags, out_e.getvalue(), err_e.getvalue()))
                    self.assertEqual(json.loads(err_e.getvalue())['error']['code'], 'EXTERNAL_PG_MISSING_ADMIN_URL')

            # With admin DSN supplied but missing business DSN, --regenerate-secrets --print-config still runs external_plan.
            adm_f = write_secret(tmp / 'adm.dsn', config()['database.external_admin_url'])
            for missing_biz_flags in (
                ['--regenerate-secrets', '--print-config'],
                ['--regenerate-secrets', '--dry-run', '--print-config'],
            ):
                with self.subTest(missing_biz_flags=missing_biz_flags):
                    out_b, err_b = io.StringIO(), io.StringIO()
                    rc_b = app.cli_main(
                        [
                            '--non-interactive', '--mode', 'storage-only', '--set', 'database.mode=external',
                            '--secret-file', f'database.external_admin_url={adm_f}', *missing_biz_flags,
                        ],
                        environ=fresh_env,
                        stdout=out_b,
                        stderr=err_b,
                    )
                    self.assertEqual(rc_b, 2, (missing_biz_flags, out_b.getvalue(), err_b.getvalue()))
                    self.assertEqual(json.loads(err_b.getvalue())['error']['code'], 'EXTERNAL_PG_MISSING_MEGA2_URL')

            # Claude R47 P2-1: local volume wipe on a persisted database.mode=external project succeeds
            # without re-supplying non-persisted external_admin_url, whereas --print-config / --dry-run still refuse.
            wipe_dep = tmp / 'wipe-dep'
            wipe_dep.mkdir(mode=0o700)
            st = options_schema.load_state(
                environ={},
                cli_values={
                    'deployment.project_name': 'alpha',
                    'deployment.mode': 'storage-only',
                    'deployment.deploy_dir': str(wipe_dep),
                    'database.mode': 'external',
                    'database.external_mega2_url': config()['database.external_mega2_url'],
                    'database.external_admin_url': config()['database.external_admin_url'],
                },
            )
            config_loader.save_explicit_state(st, wipe_dep / 'deploy-state.json', environ={})
            wipe_env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(fresh_home), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(wipe_dep)}

            out_wd, err_wd = io.StringIO(), io.StringIO()
            rc_wd = app.cli_main(
                ['wipe', '--confirm-wipe', '--yes', '--dry-run', '--set', 'deployment.project_name=alpha'],
                environ=wipe_env,
                stdout=out_wd,
                stderr=err_wd,
            )
            self.assertEqual(rc_wd, 78, err_wd.getvalue())
            self.assertEqual(json.loads(err_wd.getvalue())['error']['code'], 'DRY_RUN_CONTAINER_MUTATION_FORBIDDEN')

            wipe_calls = []
            out_w, err_w = io.StringIO(), io.StringIO()
            rc_w = app.cli_main(
                ['wipe', '--confirm-wipe', '--yes', '--set', 'deployment.project_name=alpha'],
                environ=wipe_env,
                stdout=out_w,
                stderr=err_w,
                wipe_runner=lambda cmd, **_kw: wipe_calls.append(cmd),
            )
            self.assertEqual(rc_w, 0, err_w.getvalue())
            self.assertEqual(wipe_calls, [['docker', 'compose', '-p', 'alpha', 'down', '-v']])

            for req_args in (['--non-interactive', '--print-config'], ['--non-interactive', '--dry-run']):
                out_req, err_req = io.StringIO(), io.StringIO()
                rc_req = app.cli_main(req_args, environ=wipe_env, stdout=out_req, stderr=err_req)
                self.assertEqual(rc_req, 2)
                self.assertEqual(json.loads(err_req.getvalue())['error']['code'], 'EXTERNAL_PG_MISSING_ADMIN_URL')

    def test_dl27_r49_website_db_init_command_rejects_comments_extra_statements_and_bad_argv(self):
        # Codex R48 P2-2: website-db-init structural validation must reject comment-stuffed no-ops,
        # `#` comments, trailing shell statements, trailing args, and unsupported executables/flags
        # with INVALID_WEBSITE_DB_INIT_COMMAND before publication in both dry-run and real install.
        stock = legacy_website_db_init_node_wrapper()
        bad_specs = [
            ('comment_noop', {'command': ['/bin/sh', '-ec', "true # datname = 'megaui' CREATE DATABASE megaui"]}),
            ('trailing_comment', {'command': ['/bin/sh', '-ec', stock + '\n# datname = megaui']}),
            ('extra_statement', {'command': ['/bin/sh', '-ec', stock + ' && echo extra']}),
            ('trailing_arg', {'command': ['/bin/sh', '-ec', stock, 'extra-arg']}),
            ('bad_shell', {'command': ['/bin/bash', '-ec', stock]}),
            ('missing_c_flag', {'command': ['/bin/sh', '-e', stock]}),
            ('flag_c_without_e', {'command': ['/bin/sh', '-c', stock]}),
            ('flag_lc_without_e', {'command': ['/bin/sh', '-lc', stock]}),
            ('custom_entrypoint_bypass', {'command': ['/bin/sh', '-ec', stock], 'entrypoint': ['/bin/sh', '-c', 'exit 0']}),
            ('custom_entrypoint_empty', {'command': ['/bin/sh', '-ec', stock], 'entrypoint': []}),
        ]
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql')
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            web_f = write_secret(tmp / 'web.dsn', cfg['database.external_megaui_url'])
            mig_f = write_secret(tmp / 'mig.dsn', cfg['database.external_migrator_url'])
            init_f = write_secret(tmp / 'init.dsn', cfg['database.external_db_init_admin_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}

            for label, bad_spec in bad_specs:
                model = {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24'},
                        'redis': {'image': 'redis:8'},
                        'rustfs': {'image': 'rustfs:1'},
                        'rustfs-init': {'image': 'rustfs:1'},
                        **upgrade_jobs(),
                        'mega2': {'image': 'mega2:1'},
                        'megaui-next': {'image': 'megaui:1', 'depends_on': ['website-db-init']},
                        'megaui-collab': {'image': 'collab:1'},
                        'website-db-init': {'image': 'dbinit:1', **bad_spec},
                    },
                    'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
                }
                cpath = tmp / f'{label}.json'
                cpath.write_text(json.dumps(model), encoding='utf-8')
                (bindir / 'docker').write_text(
                    '#!/bin/sh\n'
                    'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                    'if [ "$1" = "ps" ]; then exit 0; fi\n'
                    'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                    '  for arg in "$@"; do\n'
                    '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                    f'    if [ "$arg" = "--format" ]; then cat "{cpath}"; exit 0; fi\n'
                    '  done\n'
                    '  exit 0\n'
                    'fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (bindir / 'docker').chmod(0o755)
                for is_dry in (True, False):
                    with self.subTest(label=label, dry_run=is_dry):
                        proj = f'wdbi-{label}-{int(is_dry)}'
                        args = [
                            '--non-interactive', '--mode', 'megaui',
                            '--set', f'deployment.project_name={proj}',
                            '--set', 'database.mode=external',
                            '--set', 'database.external_prebuilt=false',
                            '--set', f'compose.file={cpath}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_megaui_url={web_f}',
                            '--secret-file', f'database.external_migrator_url={mig_f}',
                            '--secret-file', f'database.external_db_init_admin_url={init_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ]
                        if is_dry:
                            args.append('--dry-run')
                        out_a, err_a = io.StringIO(), io.StringIO()
                        with patch.dict(os.environ, env, clear=False):
                            rc_a = app.cli_main(args, environ=env, stdout=out_a, stderr=err_a)
                        self.assertEqual(rc_a, 2, (label, is_dry, err_a.getvalue()))
                        self.assertEqual(json.loads(err_a.getvalue())['error']['code'], 'INVALID_WEBSITE_DB_INIT_COMMAND')
                        with patch.dict(os.environ, env, clear=False), \
                                self.assertRaisesRegex(sm.Refusal, '^INVALID_WEBSITE_DB_INIT_COMMAND$'):
                            sm.cli(args)
                        proj_root = dep / 'secrets' / proj
                        self.assertFalse((proj_root / 'deploy-local.compose.yml').exists())
                        self.assertEqual(list(proj_root.glob('*.env')), [])

    def test_dl27_r49_wizard_external_topology_rejects_fifo_and_symlink_without_blocking(self):
        # Codex R48 P2-3: both pre-lock dl27_check_wizard_external_topology and post-lock apply_stack
        # check must reject a FIFO or symlinked deploy-state.json immediately without blocking.
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            target_json = tmp / 'real-state.json'
            target_json.write_text(json.dumps({'schema_version': 1, 'values': {'database.mode': 'local'}}) + '\n', encoding='utf-8')
            for kind in ('fifo', 'symlink'):
                for call_fn in ('direct', 'apply_stack'):
                    with self.subTest(kind=kind, call_fn=call_fn):
                        case_dir = tmp / f'{kind}-{call_fn}'
                        state_dir = case_dir / 'state'
                        gw_dir = state_dir / 'secrets' / 'alpha'
                        tmp_dir = case_dir / 'tmp'
                        gw_dir.mkdir(parents=True, mode=0o700)
                        tmp_dir.mkdir(parents=True, mode=0o700)
                        state_file = state_dir / 'deploy-state.json'
                        if kind == 'fifo':
                            os.mkfifo(state_file)
                        else:
                            state_file.symlink_to(target_json)
                        if call_fn == 'direct':
                            body = 'dl27_check_wizard_external_topology\n'
                        else:
                            # Test post-lock check too by failing on the second invocation after lock.
                            body = (
                                'dl06_validate_scope_evidence() { :; }\n'
                                'dl83_require_active_endpoints() { :; }\n'
                                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                            )
                        script_body = f"""
set -euo pipefail
export TMPDIR="{tmp_dir}"
export MEGA2_DEPLOY_LANG="en"
{WIZARD_BOOTSTRAP}
TMP_DIR="{tmp_dir}"
STATE_DIR="{state_dir}"
GATEWAY_DIR="{gw_dir}"
PROJECT="alpha"
MODE="storage"
ACCESS="local"
die() {{ echo "$1" >&2; exit 2; }}
{body}
"""
                        proc = subprocess.run(
                            ['bash', '-c', script_body],
                            capture_output=True,
                            text=True,
                            timeout=5,
                            check=False,
                        )
                        self.assertEqual(proc.returncode, 2, (kind, call_fn, proc.stdout, proc.stderr))
                        self.assertIn('Failed to read saved state', proc.stderr)

            # Specifically exercise the post-lock call (line 3063) when pre-lock succeeds and state_file is swapped to FIFO/symlink before lock.
            for kind in ('fifo', 'symlink'):
                with self.subTest(post_lock_swap=kind):
                    case_dir = tmp / f'postlock-{kind}'
                    state_dir = case_dir / 'state'
                    gw_dir = state_dir / 'secrets' / 'alpha'
                    tmp_dir = case_dir / 'tmp'
                    gw_dir.mkdir(parents=True, mode=0o700)
                    tmp_dir.mkdir(parents=True, mode=0o700)
                    state_file = state_dir / 'deploy-state.json'
                    state_file.write_text(json.dumps({'schema_version': 1, 'values': {'database.mode': 'local'}}) + '\n', encoding='utf-8')
                    swap_cmd = f'os.unlink(r"{state_file}"); ' + (
                        f'os.mkfifo(r"{state_file}")' if kind == 'fifo' else f'os.symlink(r"{target_json}", r"{state_file}")'
                    )
                    script_body = f"""
set -euo pipefail
export TMPDIR="{tmp_dir}"
export MEGA2_DEPLOY_LANG="en"
{WIZARD_BOOTSTRAP}
TMP_DIR="{tmp_dir}"
STATE_DIR="{state_dir}"
GATEWAY_DIR="{gw_dir}"
PROJECT="alpha"
MODE="storage"
ACCESS="local"
die() {{ echo "$1" >&2; exit 2; }}
dl83_require_active_endpoints() {{ :; }}
dl06_validate_scope_evidence() {{ python3 -I -B -c 'import os; {swap_cmd}'; }}
ENGINE_SNAPSHOT="{{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() {{ return 0; }}; dl_assert_engine_pin() {{ return 0; }}; dl_compose_caps() {{ printf "%s\\n" "{{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}}"; }}; dl_resources() {{ cat >/dev/null; printf "%s\\n" "{{\\"warnings\\":[],\\"compose\\":{{\\"up\\":{{\\"pull\\":true}},\\"run\\":{{\\"pull\\":true}}}},\\"digests\\":{{}}}}"; }}; dl_volumes() {{ cat >/dev/null; printf "%s\\n" "[]"; }}; apply_stack
"""
                    proc = subprocess.run(
                        ['bash', '-c', script_body],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 2, (kind, proc.stdout, proc.stderr))
                    self.assertIn('Failed to read saved state', proc.stderr)

            # Claude R50 P2-2: FIFO/symlink at GATEWAY_DIR/.generation.json with no deploy-state.json present
            # must fail immediately within 5s (kills W_gen_no_nonblock).
            for kind in ('fifo', 'symlink'):
                for call_fn in ('direct', 'apply_stack'):
                    with self.subTest(gen_kind=kind, call_fn=call_fn):
                        case_dir = tmp / f'gen-{kind}-{call_fn}'
                        state_dir = case_dir / 'state'
                        gw_dir = state_dir / 'secrets' / 'alpha'
                        tmp_dir = case_dir / 'tmp'
                        gw_dir.mkdir(parents=True, mode=0o700)
                        tmp_dir.mkdir(parents=True, mode=0o700)
                        gen_file = gw_dir / '.generation.json'
                        target_gen = tmp / 'real-gen.json'
                        target_gen.write_text(json.dumps({'version': 1, 'complete': True, 'database_mode': 'external'}) + '\n', encoding='utf-8')
                        if kind == 'fifo':
                            os.mkfifo(gen_file)
                        else:
                            gen_file.symlink_to(target_gen)
                        if call_fn == 'direct':
                            body = 'dl27_check_wizard_external_topology\n'
                        else:
                            body = (
                                'dl06_validate_scope_evidence() { :; }\n'
                                'dl83_require_active_endpoints() { :; }\n'
                                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack\n'
                            )
                        script_body = f"""
set -euo pipefail
export TMPDIR="{tmp_dir}"
export MEGA2_DEPLOY_LANG="en"
{WIZARD_BOOTSTRAP}
TMP_DIR="{tmp_dir}"
STATE_DIR="{state_dir}"
GATEWAY_DIR="{gw_dir}"
PROJECT="alpha"
MODE="storage"
ACCESS="local"
die() {{ echo "$1" >&2; exit 2; }}
{body}
"""
                        proc = subprocess.run(
                            ['bash', '-c', script_body],
                            capture_output=True,
                            text=True,
                            timeout=5,
                            check=False,
                        )
                        self.assertEqual(proc.returncode, 2, (kind, call_fn, proc.stdout, proc.stderr))
                        self.assertIn('Failed to read project generation metadata', proc.stderr)

    def test_dl27_r49_yaml_entrypoint_dry_real_parity_and_gc06_gaps(self):
        # Claude R48 P2-1 + P2-2:
        # 1. Dry == real parity for YAML rustfs-init.entrypoint shapes: unescaped $RUSTFS_SECRET_KEY,
        #    bare `entrypoint:`, `entrypoint: null`/`~` (R11), alias `*ep` & single-quoted flow (R8),
        #    and block-sequence continuation line (R13).
        # 2. --regenerate-secrets --dry-run --print-config & config show --set deployment.dry_run=true --regenerate-secrets
        #    with full DSNs on a project holding postgres.env -> EXTERNAL_PG_STATE_CONFLICT (R16).
        # 3. Duplicate query key (?sslmode=disable&sslmode=require, R19) and unsupported query key -> INVALID_EXTERNAL_DSN.
        # 4. Independent pinning of both STACK_MODE_MISMATCH operands (R2/R3).
        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql')
            cfg = config()
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}

            known_ep = ['/bin/sh', '-ec', '/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret']
            shapes = [
                (
                    'unescaped_var',
                    'services:\n  redis:\n    image: redis:8\n  rustfs:\n    image: rustfs:1\n'
                    '  rustfs-init:\n    image: rustfs:1\n'
                    '    entrypoint: ["/bin/sh", "-ec", "/usr/bin/rc alias set local http://rustfs:9000 rustfs $RUSTFS_SECRET_KEY && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity"]\n'
                    '  mega2:\n    image: mega2:1\n',
                    ['/bin/sh', '-ec', '/usr/bin/rc alias set local http://rustfs:9000 rustfs  && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity'],
                    False,
                ),
                (
                    'bare_empty',
                    'services:\n  redis:\n    image: redis:8\n  rustfs:\n    image: rustfs:1\n'
                    '  rustfs-init:\n    image: rustfs:1\n    entrypoint:\n'
                    '  mega2:\n    image: mega2:1\n',
                    None,
                    True,
                ),
                (
                    'yaml_null',
                    'services:\n  redis:\n    image: redis:8\n  rustfs:\n    image: rustfs:1\n'
                    '  rustfs-init:\n    image: rustfs:1\n    entrypoint: null\n'
                    '  mega2:\n    image: mega2:1\n',
                    None,
                    True,
                ),
                (
                    'yaml_tilde',
                    'services:\n  redis:\n    image: redis:8\n  rustfs:\n    image: rustfs:1\n'
                    '  rustfs-init:\n    image: rustfs:1\n    entrypoint: ~\n'
                    '  mega2:\n    image: mega2:1\n',
                    None,
                    True,
                ),
                (
                    'alias_known',
                    'x-ep: &ep ["/bin/sh", "-ec", "/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret"]\n'
                    'services:\n  redis:\n    image: redis:8\n  rustfs:\n    image: rustfs:1\n'
                    '  rustfs-init:\n    image: rustfs:1\n    entrypoint: *ep\n'
                    '  mega2:\n    image: mega2:1\n',
                    known_ep,
                    True,
                ),
                (
                    'single_quoted_flow',
                    'services:\n  redis:\n    image: redis:8\n  rustfs:\n    image: rustfs:1\n'
                    '  rustfs-init:\n    image: rustfs:1\n'
                    "    entrypoint: ['/bin/sh', '-c', '/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret']\n"
                    '  mega2:\n    image: mega2:1\n',
                    ['/bin/sh', '-c', '/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret'],
                    True,
                ),
                (
                    'block_seq_continuation',
                    'services:\n  redis:\n    image: redis:8\n  rustfs:\n    image: rustfs:1\n'
                    '  rustfs-init:\n    image: rustfs:1\n    entrypoint:\n      - /bin/sh\n      - -ec\n'
                    '      - /usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret\n        && touch /tmp/x\n'
                    '  mega2:\n    image: mega2:1\n',
                    ['/bin/sh', '-ec', '/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret && touch /tmp/x'],
                    False,
                ),
                (
                    'folded_unescaped_var',
                    'services:\n  redis:\n    image: redis:8\n  rustfs:\n    image: rustfs:1\n'
                    '  rustfs-init:\n    image: rustfs:1\n    entrypoint: >\n'
                    '      /bin/sh -ec "/usr/bin/rc alias set local http://rustfs:9000 rustfs $RUSTFS_SECRET_KEY && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity"\n'
                    '  mega2:\n    image: mega2:1\n',
                    ['/bin/sh', '-ec', '/usr/bin/rc alias set local http://rustfs:9000 rustfs  && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity'],
                    False,
                ),
                (
                    'block_seq_unescaped_var',
                    'services:\n  redis:\n    image: redis:8\n  rustfs:\n    image: rustfs:1\n'
                    '  rustfs-init:\n    image: rustfs:1\n    entrypoint:\n      - /bin/sh\n      - -ec\n'
                    '      - /usr/bin/rc alias set local http://rustfs:9000 rustfs $RUSTFS_SECRET_KEY && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity\n'
                    '  mega2:\n    image: mega2:1\n',
                    ['/bin/sh', '-ec', '/usr/bin/rc alias set local http://rustfs:9000 rustfs  && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity'],
                    False,
                ),
                (
                    'plain_scalar_unescaped_var',
                    'services:\n  redis:\n    image: redis:8\n  rustfs:\n    image: rustfs:1\n'
                    '  rustfs-init:\n    image: rustfs:1\n'
                    '    entrypoint: /bin/sh -ec "/usr/bin/rc alias set local http://rustfs:9000 rustfs $RUSTFS_SECRET_KEY && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity"\n'
                    '  mega2:\n    image: mega2:1\n',
                    ['/bin/sh', '-ec', '/usr/bin/rc alias set local http://rustfs:9000 rustfs  && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity'],
                    False,
                ),
                (
                    'single_quoted_scalar_unescaped_var',
                    'services:\n  redis:\n    image: redis:8\n  rustfs:\n    image: rustfs:1\n'
                    '  rustfs-init:\n    image: rustfs:1\n'
                    "    entrypoint: '/bin/sh -ec \"/usr/bin/rc alias set local http://rustfs:9000 rustfs $RUSTFS_SECRET_KEY && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity\"'\n"
                    '  mega2:\n    image: mega2:1\n',
                    ['/bin/sh', '-ec', '/usr/bin/rc alias set local http://rustfs:9000 rustfs  && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity'],
                    False,
                ),
                (
                    'dollar_escaped_control',
                    'services:\n  redis:\n    image: redis:8\n  rustfs:\n    image: rustfs:1\n'
                    '  rustfs-init:\n    image: rustfs:1\n'
                    '    entrypoint: ["/bin/sh", "-ec", "/usr/bin/rc alias set local http://rustfs:9000 rustfs $$RUSTFS_SECRET_KEY && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity"]\n'
                    '  mega2:\n    image: mega2:1\n',
                    ['/bin/sh', '-ec', '/usr/bin/rc alias set local http://rustfs:9000 rustfs $RUSTFS_SECRET_KEY && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity'],
                    True,
                ),
            ]
            for name, yml_text, resolved_ep, expect_ok in shapes:
                yml_path = tmp / f'ep-{name}.yml'
                yml_path.write_text(yml_text, encoding='utf-8')
                resolved_model = {
                    'services': {
                        'redis': {'image': 'redis:8'},
                        'rustfs': {'image': 'rustfs:1'},
                        'rustfs-init': {'image': 'rustfs:1', **({'entrypoint': resolved_ep} if resolved_ep is not None else {})},
                        **upgrade_jobs(),
                        'mega2': {'image': 'mega2:1'},
                    }
                }
                resolved_json = tmp / f'ep-{name}.json'
                resolved_json.write_text(json.dumps(resolved_model), encoding='utf-8')
                (bindir / 'docker').write_text(
                    '#!/bin/sh\n'
                    'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                    'if [ "$1" = "ps" ]; then exit 0; fi\n'
                    'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                    '  for arg in "$@"; do\n'
                    '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                    f'    if [ "$arg" = "--format" ]; then cat "{resolved_json}"; exit 0; fi\n'
                    '  done\n'
                    '  exit 0\n'
                    'fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (bindir / 'docker').chmod(0o755)
                for is_dry in (True, False):
                    with self.subTest(ep_shape=name, dry_run=is_dry):
                        proj = f'ep-{name}-{int(is_dry)}'
                        args = [
                            '--non-interactive', '--mode', 'storage-only',
                            '--set', f'deployment.project_name={proj}',
                            '--set', 'database.mode=external',
                            '--set', f'compose.file={yml_path}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ]
                        if is_dry:
                            args.append('--dry-run')
                        out_e, err_e = io.StringIO(), io.StringIO()
                        with patch.dict(os.environ, env, clear=False):
                            rc_e = app.cli_main(args, environ=env, stdout=out_e, stderr=err_e)
                        if expect_ok:
                            self.assertEqual(rc_e, 0, (name, is_dry, err_e.getvalue()))
                        else:
                            self.assertEqual(rc_e, 2, (name, is_dry, out_e.getvalue(), err_e.getvalue()))
                            self.assertEqual(json.loads(err_e.getvalue())['error']['code'], 'UNSUPPORTED_RUSTFS_INIT_ENTRYPOINT')

            # 2. R16: --regenerate-secrets --dry-run --print-config and config show --set deployment.dry_run=true --regenerate-secrets
            #    with full DSNs on a project holding postgres.env -> EXTERNAL_PG_STATE_CONFLICT.
            pg_conflict_root = dep / 'secrets' / 'r16conflict'
            sm.ensure_project_secrets(pg_conflict_root, 'storage-only')
            for conflict_argv in (
                [
                    '--non-interactive', '--mode', 'storage-only',
                    '--set', 'deployment.project_name=r16conflict',
                    '--set', 'database.mode=external',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--regenerate-secrets', '--dry-run', '--print-config',
                ],
                [
                    'config', 'show', '--non-interactive', '--mode', 'storage-only',
                    '--set', 'deployment.project_name=r16conflict',
                    '--set', 'database.mode=external',
                    '--set', 'deployment.dry_run=true',
                    '--secret-file', f'database.external_mega2_url={app_f}',
                    '--secret-file', f'database.external_admin_url={adm_f}',
                    '--regenerate-secrets',
                ],
            ):
                with self.subTest(r16_argv=conflict_argv):
                    out_r16, err_r16 = io.StringIO(), io.StringIO()
                    with patch.dict(os.environ, env, clear=False):
                        rc_r16 = app.cli_main(conflict_argv, environ=env, stdout=out_r16, stderr=err_r16)
                    self.assertEqual(rc_r16, 2, (conflict_argv, out_r16.getvalue(), err_r16.getvalue()))
                    self.assertEqual(json.loads(err_r16.getvalue())['error']['code'], 'EXTERNAL_PG_STATE_CONFLICT')

            # 3. R19 + allowlist: duplicate query key and unsupported query key assert INVALID_EXTERNAL_DSN.
            for bad_dsn in (
                'postgresql://app:pw@pg.invalid/a?sslmode=disable&sslmode=require',
                'postgresql://app:pw@pg.invalid/a?sslmode=require&unknown_param=1',
            ):
                with self.subTest(bad_dsn=bad_dsn), self.assertRaisesRegex(sm.Refusal, '^INVALID_EXTERNAL_DSN$'):
                    sm.pg_parts(bad_dsn)

            # 4. R2/R3: pin both operands of STACK_MODE_MISMATCH independently.
            for op_name in ('recorded_only', 'gen_files_only'):
                with self.subTest(stack_mismatch_op=op_name):
                    op_proj = f'smm-{op_name}'
                    op_root = dep / 'secrets' / op_proj
                    op_root.mkdir(parents=True, mode=0o700)
                    if op_name == 'recorded_only':
                        sm.atomic_write(op_root / 'megaui-next.env', 'BETTER_AUTH_SECRET=x\n')
                        sm.atomic_write(
                            op_root / sm.GENERATION_FILE,
                            json.dumps({'version': 1, 'complete': True, 'files': ['mega2.env', 'rustfs.env', 'rustfs-init.env']}) + '\n',
                        )
                    else:
                        sm.atomic_write(
                            op_root / sm.GENERATION_FILE,
                            json.dumps({'version': 1, 'complete': True, 'files': ['mega2.env', 'rustfs.env', 'rustfs-init.env', 'megaui-next.env']}) + '\n',
                        )
                    imp_st = config_loader.load_state(
                        environ=env,
                        cli_ops=[
                            ('cli_flag', ('deployment.non_interactive', True)),
                            ('set', f'deployment.project_name={op_proj}'),
                            ('set', 'database.mode=external'),
                            ('set', 'database.external_prebuilt=true'),
                            ('secret-file', f'database.external_mega2_url={app_f}'),
                            ('secret-file', f'database.external_admin_url={adm_f}'),
                        ],
                    )
                    imp_st['values']['deployment.mode'] = 'storage-only'
                    imp_st['provenance']['deployment.mode'] = 'default'
                    with patch.dict(os.environ, env, clear=False), \
                            self.assertRaisesRegex(sm.Refusal, r'^STACK_MODE_MISMATCH\b'):
                        sm.install_external_from_state(imp_st, environ=env)

    def test_dl27_r51_website_db_init_migration_and_tenant_web_and_incomplete_gendoc_guard(self):
        # 1. Codex R50 P1-1 & P1-2: both stock templates pass, truncated create-only form,
        #    CREATE  DATABASE megaui (double space), and collapsed-newline script are rejected
        #    with INVALID_WEBSITE_DB_INIT_COMMAND in both dry-run and real install (even for /tenant_web),
        #    while canonical stock script with /tenant_web rewrites BOTH SELECT and CREATE DATABASE.
        stock = legacy_website_db_init_node_wrapper()
        for tpl_name in ('linux-megaui-compose.yml', 'macos-orbstack-megaui-compose.yml'):
            command = template_init_command(STAGE / tpl_name)
            self.assertEqual(command, ['node', '--import', 'tsx', '/app/packages/database/src/migrate-locked.ts'])
            script = compose_gen.validate_website_db_init_command(
                {'services': {'website-db-init': {'command': command}}},
                target='tenant_web',
            )
            self.assertTrue(script.endswith('exec ' + ' '.join(command)))
            with self.assertRaisesRegex(sm.Refusal, 'INVALID_WEBSITE_DB_INIT_COMMAND'):
                compose_gen.validate_website_db_init_command(
                    {'services': {'website-db-init': {'command': command + ['--unrecognized']}}},
                    target='tenant_web',
                )

        truncated_create_only = '\n'.join(stock.splitlines()[:-1])
        double_space_create = stock.replace('CREATE DATABASE megaui', 'CREATE  DATABASE megaui')
        collapsed_newlines = ' '.join(stock.split())
        appended_extra_line = stock.rstrip('\n') + '\npsql "$DATABASE_ADMIN_URL" -c "DROP DATABASE x"\n'
        self.assertNotEqual(truncated_create_only, stock)
        self.assertNotEqual(double_space_create, stock)
        self.assertNotEqual(collapsed_newlines, stock)
        self.assertNotEqual(appended_extra_line, stock)

        with TemporaryDirectory() as temp:
            tmp = Path(temp)
            bindir = tmp / 'bin'
            bindir.mkdir()
            write_psql_stub(bindir / 'psql', web_db='tenant_web')
            cfg = config()
            cfg['database.external_megaui_url'] = url('web', 'tenant_web')
            cfg['database.external_migrator_url'] = url('migrate', 'tenant_web')
            app_f = write_secret(tmp / 'app.dsn', cfg['database.external_mega2_url'])
            web_f = write_secret(tmp / 'web.dsn', cfg['database.external_megaui_url'])
            mig_f = write_secret(tmp / 'mig.dsn', cfg['database.external_migrator_url'])
            init_f = write_secret(tmp / 'init.dsn', cfg['database.external_db_init_admin_url'])
            adm_f = write_secret(tmp / 'adm.dsn', cfg['database.external_admin_url'])
            dep = tmp / 'dep'
            env = {'PATH': f'{bindir}:/bin:/usr/bin', 'HOME': str(tmp), 'TMPDIR': str(tmp), 'MEGA2_DEPLOY_DIR': str(dep)}

            for bad_label, bad_script in (
                ('truncated_create_only', truncated_create_only),
                ('double_space_create', double_space_create),
                ('collapsed_newlines', collapsed_newlines),
                ('appended_extra_line', appended_extra_line),
            ):
                bad_model = {
                    'services': {
                        'postgres': {'image': 'postgres:18.7-alpine3.24'},
                        'redis': {'image': 'redis:8'},
                        'rustfs': {'image': 'rustfs:1'},
                        'rustfs-init': {'image': 'rustfs:1'},
                        **upgrade_jobs(),
                        'mega2': {'image': 'mega2:1'},
                        'megaui-next': {'image': 'megaui:1', 'depends_on': ['website-db-init']},
                        'megaui-collab': {'image': 'collab:1'},
                        'website-db-init': {'image': 'dbinit:1', 'command': ['/bin/sh', '-ec', bad_script]},
                    },
                    'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
                }
                cpath = tmp / f'{bad_label}.json'
                cpath.write_text(json.dumps(bad_model), encoding='utf-8')
                (bindir / 'docker').write_text(
                    '#!/bin/sh\n'
                    'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                    'if [ "$1" = "ps" ]; then exit 0; fi\n'
                    'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                    '  for arg in "$@"; do\n'
                    '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                    f'    if [ "$arg" = "--format" ]; then cat "{cpath}"; exit 0; fi\n'
                    '  done\n'
                    '  exit 0\n'
                    'fi\n'
                    'exit 0\n',
                    encoding='utf-8',
                )
                (bindir / 'docker').chmod(0o755)
                for is_dry in (True, False):
                    with self.subTest(bad_label=bad_label, dry_run=is_dry):
                        proj = f'r51-{bad_label}-{int(is_dry)}'
                        args = [
                            '--non-interactive', '--mode', 'megaui',
                            '--set', f'deployment.project_name={proj}',
                            '--set', 'database.mode=external',
                            '--set', 'database.external_prebuilt=false',
                            '--set', f'compose.file={cpath}',
                            '--secret-file', f'database.external_mega2_url={app_f}',
                            '--secret-file', f'database.external_megaui_url={web_f}',
                            '--secret-file', f'database.external_migrator_url={mig_f}',
                            '--secret-file', f'database.external_db_init_admin_url={init_f}',
                            '--secret-file', f'database.external_admin_url={adm_f}',
                        ]
                        if is_dry:
                            args.append('--dry-run')
                        out_b, err_b = io.StringIO(), io.StringIO()
                        with patch.dict(os.environ, env, clear=False):
                            rc_b = app.cli_main(args, environ=env, stdout=out_b, stderr=err_b)
                        self.assertEqual(rc_b, 2, (bad_label, is_dry, err_b.getvalue()))
                        self.assertEqual(json.loads(err_b.getvalue())['error']['code'], 'INVALID_WEBSITE_DB_INIT_COMMAND')
                        with patch.dict(os.environ, env, clear=False), \
                                self.assertRaisesRegex(sm.Refusal, '^INVALID_WEBSITE_DB_INIT_COMMAND$'):
                            sm.cli(args)
                        proj_root = dep / 'secrets' / proj
                        self.assertFalse((proj_root / 'deploy-local.compose.yml').exists())
                        self.assertEqual(list(proj_root.glob('*.env')), [])

            # Positive non-default /tenant_web verification across dry-run and real install.
            good_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                    'megaui-next': {'image': 'megaui:1', 'depends_on': ['website-db-init']},
                    'megaui-collab': {'image': 'collab:1'},
                    'website-db-init': {'image': 'dbinit:1', 'command': ['/bin/sh', '-ec', stock]},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            good_cpath = tmp / 'good_tenant_web.json'
            good_cpath.write_text(json.dumps(good_model), encoding='utf-8')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                f'    if [ "$arg" = "--format" ]; then cat "{good_cpath}"; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            good_args = [
                '--non-interactive', '--mode', 'megaui',
                '--set', 'deployment.project_name=tenantwebok',
                '--set', 'database.mode=external',
                '--set', 'database.external_prebuilt=false',
                '--set', f'compose.file={good_cpath}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_megaui_url={web_f}',
                '--secret-file', f'database.external_migrator_url={mig_f}',
                '--secret-file', f'database.external_db_init_admin_url={init_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            with patch.dict(os.environ, env, clear=False):
                out_dry, err_dry = io.StringIO(), io.StringIO()
                self.assertEqual(app.cli_main([*good_args, '--dry-run'], environ=env, stdout=out_dry, stderr=err_dry), 0, err_dry.getvalue())
                out_ok, err_ok = io.StringIO(), io.StringIO()
                self.assertEqual(app.cli_main(good_args, environ=env, stdout=out_ok, stderr=err_ok), 0, err_ok.getvalue())
            published_cmp = json.loads((dep / 'secrets' / 'tenantwebok' / 'deploy-local.compose.yml').read_text(encoding='utf-8'))
            init_cmd_str = published_cmp['services']['website-db-init']['command'][-1]
            self.assertIn("datname = 'tenant_web'", init_cmd_str)
            self.assertIn('CREATE DATABASE \\"tenant_web\\"', init_cmd_str)
            self.assertNotIn('CREATE DATABASE megaui', init_cmd_str)
            self.assertNotIn("datname = 'megaui'", init_cmd_str)
            self.assertIn('cd /app/packages/database && pnpm exec drizzle-kit migrate', init_cmd_str)

            # 2. Claude R50 P2-1 / R51 P2-1 (GC-06): drive the complete=False, database_mode='external'
            #    first-install crash window through the production install entrypoint (app.cli_main with
            #    sm.publish wrapped to exit right after mark_complete=False when deploy-state.json is absent)
            #    and verify dl27_check_wizard_external_topology still refuses with DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED.
            crash_state = tmp / 'crash-state'
            crash_gw = crash_state / 'secrets' / 'alpha'
            crash_tmp = tmp / 'crash-tmp'
            crash_state.mkdir(parents=True, mode=0o700)
            crash_tmp.mkdir(parents=True, mode=0o700)
            so_cpath = tmp / 'so_crash.json'
            so_model = {
                'services': {
                    'postgres': {'image': 'postgres:18.7-alpine3.24'},
                    'redis': {'image': 'redis:8'},
                    'rustfs': {'image': 'rustfs:1'},
                    'rustfs-init': {'image': 'rustfs:1'},
                    **upgrade_jobs(),
                    'mega2': {'image': 'mega2:1'},
                },
                'volumes': {'mega2-postgres': {}, 'mega2-data': {}, 'mega2-rustfs': {}},
            }
            so_cpath.write_text(json.dumps(so_model), encoding='utf-8')
            (bindir / 'docker').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "volume" ] && [ "$2" = "ls" ]; then exit 0; fi\n'
                'if [ "$1" = "ps" ]; then exit 0; fi\n'
                'if [ "$1" = "compose" ] && [ "$2" = "-p" ]; then\n'
                '  for arg in "$@"; do\n'
                '    if [ "$arg" = "--quiet" ]; then exit 0; fi\n'
                f'    if [ "$arg" = "--format" ]; then cat "{so_cpath}"; exit 0; fi\n'
                '  done\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding='utf-8',
            )
            (bindir / 'docker').chmod(0o755)
            crash_args = [
                '--non-interactive', '--mode', 'storage-only',
                '--set', 'deployment.project_name=alpha',
                '--set', 'database.mode=external',
                '--set', f'compose.file={so_cpath}',
                '--secret-file', f'database.external_mega2_url={app_f}',
                '--secret-file', f'database.external_admin_url={adm_f}',
            ]
            crash_env = {**env, 'MEGA2_DEPLOY_DIR': str(crash_state), 'TMPDIR': str(crash_tmp)}
            crash_runner = (
                'import json, os, sys\n'
                'sys.path.insert(0, sys.argv[1])\n'
                'from deploy_local.py import app, secrets_mgr as sm\n'
                'orig_publish = sm.publish\n'
                'def wrapped_publish(*a, **k):\n'
                '    res = orig_publish(*a, **k)\n'
                '    if k.get("mark_complete") is False:\n'
                '        os._exit(9)\n'
                '    return res\n'
                'sm.publish = wrapped_publish\n'
                'sys.exit(app.cli_main(json.loads(sys.argv[2])))\n'
            )
            proc_crash = subprocess.run(
                [sys.executable, '-I', '-B', '-c', crash_runner, str(STAGE / 'scripts'), json.dumps(crash_args)],
                env=crash_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc_crash.returncode, 9, (proc_crash.stdout, proc_crash.stderr))
            self.assertFalse((crash_state / 'deploy-state.json').exists())
            gen_crash = json.loads((crash_gw / sm.GENERATION_FILE).read_text(encoding='utf-8'))
            self.assertIs(gen_crash['complete'], False)
            self.assertEqual(gen_crash['database_mode'], 'external')
            guard_script = f"""
set -euo pipefail
export TMPDIR="{crash_tmp}"
export MEGA2_DEPLOY_LANG="en"
source "{SCRIPT}"
TMP_DIR="{crash_tmp}"
STATE_DIR="{crash_state}"
GATEWAY_DIR="{crash_gw}"
PROJECT="alpha"
MODE="storage"
ACCESS="local"
die() {{ echo "$1" >&2; exit 2; }}
dl27_check_wizard_external_topology
"""
            proc_guard = subprocess.run(['bash', '-c', guard_script], capture_output=True, text=True, timeout=10, check=False)
            self.assertEqual(proc_guard.returncode, 2, (proc_guard.stdout, proc_guard.stderr))
            self.assertIn('DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED', proc_guard.stderr)
