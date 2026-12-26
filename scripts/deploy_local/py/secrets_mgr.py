"""Project credentials. Call mutation functions under the project's install lock."""
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from urllib.parse import quote, unquote, urlsplit


class Refusal(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def checked(value):
    if not isinstance(value, str) or not value or re.search(r'[\x00-\x1f\x7f-\x9f]', value):
        raise Refusal('INVALID_SECRET')
    return value


def project_dir(deploy_dir, project):
    if not re.fullmatch('[a-z0-9][a-z0-9_.-]{0,62}', project):
        raise Refusal('INVALID_PROJECT')
    return Path(deploy_dir).expanduser().absolute() / 'secrets' / project


def _schema():
    from . import options_schema as schema
    return schema


def _assert_safe_path(path):
    schema = _schema()
    try:
        return schema._assert_no_symlink_path(path)
    except schema.ConfigError as exc:
        raise Refusal(exc.code) from exc


def private_root(root, create=False):
    root = Path(root)
    _assert_safe_path(root)
    if root.is_symlink() or root.parent.is_symlink():
        raise Refusal('UNSAFE_PROJECT')
    if create:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.exists():
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise Refusal('UNSAFE_PROJECT')
        if create:
            root.chmod(0o700)


def _open_regular(path, max_size=1048576, *, binary=False):
    path = Path(path)
    _assert_safe_path(path)
    try:
        info = path.lstat()
    except OSError as exc:
        raise Refusal('UNSAFE_CREDENTIAL_FILE') from exc
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or info.st_size > max_size):
        raise Refusal('UNSAFE_CREDENTIAL_FILE')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise Refusal('UNSAFE_CREDENTIAL_FILE') from exc
    fd_owned = False
    try:
        current = os.fstat(fd)
        if not stat.S_ISREG(current.st_mode) or not os.path.samestat(info, current):
            raise Refusal('CREDENTIAL_CHANGED')
        if binary:
            handle = os.fdopen(fd, 'rb')
        else:
            handle = os.fdopen(fd, 'r', encoding='utf-8', newline='')
        fd_owned = True
    except BaseException:
        if not fd_owned:
            os.close(fd)
        raise
    return info, handle


def read_private_bytes(path):
    path = Path(path)
    info, handle = _open_regular(path, binary=True)
    if stat.S_IMODE(info.st_mode) != 0o600:
        handle.close()
        raise Refusal('UNSAFE_CREDENTIAL_FILE')
    with handle:
        if not os.path.samestat(info, os.fstat(handle.fileno())):
            raise Refusal('CREDENTIAL_CHANGED')
        return handle.read()


def read_private(path):
    raw = read_private_bytes(path)
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise Refusal('INVALID_SERVICE_ENV') from exc


def read_regular_text(path):
    _info, handle = _open_regular(path, max_size=8 * 1048576)
    with handle:
        return handle.read()


def sync_dir(root):
    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path, text):
    path = Path(path)
    _assert_safe_path(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
            os.fchmod(fd, 0o600)
            f.write(text)
            f.flush()
            os.fsync(fd)
        os.replace(tmp, path)
        sync_dir(path.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


PG = 'database.password'
ACCESS = 'secrets.rustfs_access_key'
S3 = 'secrets.rustfs_secret_key'
ADMIN = 'secrets.admin_token'
AUTH = 'secrets.auth_secret'
MAIL = 'secrets.mail_token'
COLLAB = 'secrets.collab_token'
BINDINGS = {
    'postgres': {'POSTGRES_PASSWORD': PG},
    'rustfs': {'RUSTFS_ACCESS_KEY': ACCESS, 'RUSTFS_SECRET_KEY': S3},
    'rustfs-init': {'RUSTFS_ACCESS_KEY': ACCESS, 'RUSTFS_SECRET_KEY': S3},
    'mega2': {'MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID': ACCESS,
              'MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY': S3,
              'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN': ADMIN},
    'megaui-next': {'BETTER_AUTH_SECRET': AUTH, 'MEGA2_INTERNAL_ADMIN_BEARER': ADMIN,
                    'MEGA_COLLAB_INTERNAL_TOKEN': COLLAB, 'MEGA2_INTERNAL_MAIL_BEARER': MAIL,
                    'S3_ACCESS_KEY_ID': ACCESS, 'S3_ACCESS_KEY_SECRET': S3},
    'megaui-collab': {'MEGA_COLLAB_INTERNAL_TOKEN': COLLAB},
}
DB_KEYS = {'MEGA_DATABASE__DB_URL', 'DATABASE_URL', 'DATABASE_ADMIN_URL', 'MEGA_DATABASE__VIEWS_URL'}
WEB_SECRETS = {'GOOGLE_CLIENT_SECRET': 'megaui.google_secret', 'GITHUB_CLIENT_SECRET': 'megaui.github_secret',
               'SMTP_PASS': 'megaui.smtp_password', 'RESEND_API_KEY': 'megaui.resend_key', 'AI_API_KEY': 'ai.api_key'}
BINDINGS['megaui-next'].update(WEB_SECRETS)
SERVICE_KEYS = DB_KEYS.union(*(mapping.keys() for mapping in BINDINGS.values()))
MANAGED_ENV_SERVICES = frozenset(BINDINGS) | {'website-db-init'}


def _validate_live_files(root, dest=None):
    root = Path(root)
    private_root(root, create=False)
    if root.exists():
        try:
            entries = sorted(root.iterdir())
        except OSError as exc:
            raise Refusal('UNSAFE_PROJECT') from exc
        env_targets = {root / f'{name}.env' for name in MANAGED_ENV_SERVICES}
        for entry in entries:
            if entry.name.endswith('.env'):
                env_targets.add(entry)
        for target in sorted(env_targets):
            if os.path.lexists(target):
                read_env(target)
    if dest is not None and str(dest):
        dest_path = Path(dest)
        _assert_safe_path(dest_path)
        if os.path.lexists(dest_path):
            try:
                info = dest_path.lstat()
            except OSError as exc:
                raise Refusal('UNSAFE_CREDENTIAL_FILE') from exc
            if (stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()):
                raise Refusal('UNSAFE_CREDENTIAL_FILE')


def required(mode, local=True):
    if mode not in ('megaui', 'storage-only'):
        raise Refusal('INVALID_MODE')
    return [ACCESS, S3] + ([PG] if local else []) + ([ADMIN, AUTH, MAIL, COLLAB] if mode == 'megaui' else [])


def pg_dsn(password, database, address='postgres:5432', user='mega2'):
    if not re.fullmatch(r'[a-zA-Z0-9.-]+:[0-9]+', address):
        raise Refusal('INVALID_PG_ADDRESS')
    return 'postgres://{}:{}@{}/{}'.format(quote(checked(user), safe=''), quote(checked(password), safe=''),
                                            address, quote(checked(database), safe=''))


def local_dsn_matches(value, password, database=None):
    if not value:
        return False
    uri = urlsplit(checked(value))
    try:
        _ = uri.port
        parsed_pw = unquote(uri.password or '', errors='strict')
        parsed_db = unquote(uri.path[1:], errors='strict') if uri.path.startswith('/') else ''
    except (UnicodeDecodeError, ValueError):
        return False
    return (uri.scheme in ('postgres', 'postgresql') and uri.username == 'mega2'
            and uri.hostname in ('postgres', 'localhost', '127.0.0.1', '::1')
            and parsed_pw == password
            and (database is None or (uri.path.startswith('/') and parsed_db == database)))


def service_env(mode, values, address='postgres:5432'):
    env = {}
    for name, mapping in BINDINGS.items():
        if name.startswith('megaui') and mode != 'megaui':
            continue
        if name == 'postgres' and PG not in values:
            continue
        env[name] = {key: checked(values[field]) for key, field in mapping.items() if field in values}
    if PG in values:
        env['mega2']['MEGA_DATABASE__DB_URL'] = pg_dsn(values[PG], 'mega2', address)
        if mode == 'megaui':
            web = pg_dsn(values[PG], 'megaui', address)
            env['megaui-next']['DATABASE_URL'] = web
            env['website-db-init'] = {'DATABASE_URL': web, 'DATABASE_ADMIN_URL': pg_dsn(values[PG], 'postgres', address)}
    return env


def read_env(path):
    pairs = {}
    for line in read_private(path).split('\n'):
        if not line:
            continue
        key, sep, value = line.partition('=')
        if not sep or key in pairs or not re.fullmatch('[A-Z][A-Z_0-9]*', key):
            raise Refusal('INVALID_SERVICE_ENV')
        pairs[key] = checked(value)
    return pairs


def _restore_file(path, text, mode=0o600):
    """Best-effort atomic restore used during rollback without failing on sync_dir."""
    path = Path(path)
    _assert_safe_path(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
            os.fchmod(fd, mode)
            f.write(text)
            f.flush()
            os.fsync(fd)
        os.replace(tmp, path)
        try:
            sync_dir(path.parent)
        except BaseException:
            pass
    finally:
        Path(tmp).unlink(missing_ok=True)


def publish(root, env, retire=()):
    payloads = {}
    for name, data in env.items():
        if not re.fullmatch('[a-z0-9-]+', name):
            raise Refusal('INVALID_SERVICE')
        payloads[name] = ''.join(f'{key}={checked(value)}\n' for key, value in sorted(data.items()))
    retire_names = []
    for name in sorted(set(retire) - set(payloads)):
        if not re.fullmatch('[a-z0-9-]+', name):
            raise Refusal('INVALID_SERVICE')
        retire_names.append(name)
    root = Path(root)
    root_existed = os.path.lexists(root)
    private_root(root, create=True)
    backups = {}
    staged = {}
    retire_targets = []
    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_term = signal.getsignal(signal.SIGTERM) if is_main_thread else None

    def _on_term(_signum, _frame):
        raise SystemExit(143)

    if is_main_thread:
        signal.signal(signal.SIGTERM, _on_term)
    try:
        for name, text in payloads.items():
            target = root / (name + '.env')
            _assert_safe_path(target)
            backups[target] = read_private(target) if os.path.lexists(target) else None
            fd, tmp = tempfile.mkstemp(dir=root)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    os.fchmod(fd, 0o600)
                    f.write(text)
                    f.flush()
                    os.fsync(fd)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
            staged[target] = Path(tmp)
        for name in retire_names:
            target = root / (name + '.env')
            _assert_safe_path(target)
            if os.path.lexists(target):
                backups[target] = read_private(target)
                retire_targets.append(target)
        for target, tmp_path in staged.items():
            os.replace(tmp_path, target)
        for target in retire_targets:
            target.unlink(missing_ok=True)
        sync_dir(root)
    except BaseException:
        for tmp_path in staged.values():
            tmp_path.unlink(missing_ok=True)
        for target, prev in backups.items():
            try:
                if prev is None:
                    target.unlink(missing_ok=True)
                else:
                    _restore_file(target, prev, 0o600)
            except BaseException:
                pass
        try:
            sync_dir(root)
        except BaseException:
            pass
        if not root_existed:
            try:
                root.rmdir()
            except BaseException:
                pass
        raise
    finally:
        if is_main_thread:
            signal.signal(signal.SIGTERM, prev_term)


def saved_values(root):
    values = {}
    for name, mapping in BINDINGS.items():
        path = root / (name + '.env')
        if path.exists() or path.is_symlink():
            for key, value in read_env(path).items():
                if key in mapping and values.setdefault(mapping[key], value) != value:
                    raise Refusal('CREDENTIAL_CONFLICT')
    return values


MEGAUI_ONLY_ENV_FILES = ('megaui-next.env', 'megaui-collab.env', 'website-db-init.env')
MEGAUI_COMPOSE_SERVICES = frozenset({'megaui-next', 'website-next', 'megaui-collab', 'website-db-init'})


def _is_recorded_megaui_deployment(root, saved):
    root = Path(root)
    for filename in MEGAUI_ONLY_ENV_FILES:
        if os.path.lexists(root / filename):
            return True
    compose_path = root / 'deploy-local.compose.yml'
    if os.path.lexists(compose_path):
        raw_compose = read_regular_text(compose_path)
        if raw_compose.lstrip().startswith('{'):
            try:
                doc = json.loads(raw_compose)
            except ValueError as exc:
                raise Refusal('INVALID_SERVICE_ENV') from exc
            if isinstance(doc, dict) and isinstance(doc.get('services'), dict):
                if set(doc['services']) & MEGAUI_COMPOSE_SERVICES:
                    return True
    megaui_only_keys = (set(required('megaui')) - set(required('storage-only'))) | set(WEB_SECRETS.values())
    return bool(set(saved) & megaui_only_keys)


EXPECTED_DB_BY_SERVICE_KEY = {
    ('mega2', 'MEGA_DATABASE__DB_URL'): 'mega2',
    ('mega2', 'MEGA_DATABASE__VIEWS_URL'): 'mega2',
    ('megaui-next', 'DATABASE_URL'): 'megaui',
    ('website-db-init', 'DATABASE_URL'): 'megaui',
    ('website-db-init', 'DATABASE_ADMIN_URL'): 'postgres',
}


def _assert_complete_service_envs(root, mode):
    root = Path(root)
    if not root.exists():
        raise Refusal('UNMANAGED_VOLUME')
    expected_services = service_env(mode, {k: 'probe' for k in required(mode)})
    for svc_name, expected_keys in expected_services.items():
        env_path = root / f'{svc_name}.env'
        if not os.path.lexists(env_path):
            raise Refusal('UNMANAGED_VOLUME')
        pairs = read_env(env_path)
        if set(expected_keys) - pairs.keys():
            raise Refusal('UNMANAGED_VOLUME')


def _assert_saved_db_dsns(root, saved):
    if PG not in saved:
        return
    root = Path(root)
    for name in ('mega2', 'megaui-next', 'website-db-init'):
        path = root / (name + '.env')
        if not path.exists():
            continue
        for key, value in read_env(path).items():
            if key in DB_KEYS:
                expected_db = EXPECTED_DB_BY_SERVICE_KEY.get((name, key))
                if not local_dsn_matches(value, saved[PG], database=expected_db):
                    raise Refusal('CREDENTIAL_CONFLICT')


def _assert_complete_recorded_megaui(root, mode, saved):
    if mode != 'megaui' or not _is_recorded_megaui_deployment(root, saved):
        return
    if set(required('megaui')) - saved.keys():
        raise Refusal('UNMANAGED_VOLUME')
    _assert_complete_service_envs(root, 'megaui')


def retained(pgdata):
    if not pgdata:
        return False
    path = Path(pgdata)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        raise Refusal('UNSAFE_BIND')
    if not stat.S_ISDIR(info.st_mode):
        return True
    try:
        return any(path.iterdir())
    except OSError:
        return True


def ensure_project_secrets(root, mode='storage-only', explicit_secrets=None, *, existing=False,
                           pgdata=None, dry_run=False, address='postgres:5432', wipe=False, rustfs=None):
    root = Path(root)
    _validate_live_files(root)
    saved = saved_values(root)
    needed = required(mode)
    has_retained_bind = retained(pgdata) or retained(rustfs)
    if wipe and (has_retained_bind or existing):
        raise Refusal('UNMANAGED_VOLUME')
    has_existing_state = existing or has_retained_bind or (not wipe and (saved or any(root.glob('*.env'))))
    if not wipe:
        if has_existing_state:
            _assert_complete_service_envs(root, 'storage-only')
        _assert_complete_recorded_megaui(root, mode, saved)
    _assert_saved_db_dsns(root, saved)
    values = {}
    if mode == 'megaui':
        needed.extend(key for key in WEB_SECRETS.values()
                      if key in saved or (explicit_secrets or {}).get(key) is not None)
    for key in needed:
        supplied = (explicit_secrets or {}).get(key)
        if not wipe and key in saved and supplied is not None and supplied != saved[key]:
            if key in WEB_SECRETS.values():
                values[key] = checked(supplied)
                continue
            raise Refusal('ROTATION_REQUIRED')
        if wipe:
            value = supplied
        else:
            value = saved.get(key, supplied)
        values[key] = secrets.token_hex(32) if value is None else checked(value)
    env = service_env(mode, values, address)
    if not dry_run:
        retire = (MANAGED_ENV_SERVICES - set(env)) if wipe else ()
        publish(root, env, retire=retire)
    return env


def quiet(command, payload='', env=None):
    if not isinstance(command, (list, tuple)) or not command:
        raise Refusal('PROBE_FAILED')
    head = command[0]
    if head == 'docker':
        argv = ['docker', *command[1:]]
    elif head == 'psql':
        argv = ['psql', *command[1:]]
    else:
        raise Refusal('PROBE_FAILED')
    result = subprocess.run(argv, input=payload, text=True, capture_output=True,
                            env=env, timeout=15, check=False)
    if result.returncode:
        raise Refusal('PROBE_FAILED')
    return result.stdout


PROJECT_VOLUMES = ('mega2-postgres', 'mega2-redis', 'mega2-rustfs', 'mega2-data')


def model_volume_names(model, project):
    if not isinstance(model, dict):
        return set()
    names = set()
    top_volumes = model.get('volumes') or {}
    if not isinstance(top_volumes, dict):
        top_volumes = {}
    for vol_key, vol_spec in top_volumes.items():
        if isinstance(vol_spec, dict):
            explicit_name = vol_spec.get('name')
            if isinstance(explicit_name, str) and explicit_name.strip():
                names.add(explicit_name.strip())
                continue
            if vol_spec.get('external'):
                names.add(vol_key)
                continue
        names.add(f'{project}_{vol_key}')
    for svc_name in ('postgres', 'rustfs'):
        for mount in (model.get('services') or {}).get(svc_name, {}).get('volumes', []):
            if isinstance(mount, dict) and mount.get('type') == 'volume':
                src = mount.get('source')
                if isinstance(src, str) and src.strip():
                    clean = src.strip()
                    vol_spec = top_volumes.get(clean)
                    if isinstance(vol_spec, dict):
                        explicit_name = vol_spec.get('name')
                        if isinstance(explicit_name, str) and explicit_name.strip():
                            names.add(explicit_name.strip())
                            continue
                        if vol_spec.get('external'):
                            names.add(clean)
                            continue
                    if clean in top_volumes:
                        names.add(f'{project}_{clean}')
                    else:
                        names.add(clean)
                        names.add(f'{project}_{clean}')
    return names


def inspect_volumes(project, volume_names=None, model=None):
    names = {line.strip() for line in quiet(['docker', 'volume', 'ls', '--format', '{{.Name}}']).splitlines() if line.strip()}
    labels = quiet(['docker', 'volume', 'ls', '-q', '--filter', 'label=com.docker.compose.project=' + project])
    expected = {f'{project}_{vol}' for vol in (volume_names or PROJECT_VOLUMES)} | model_volume_names(model, project)
    return bool(labels.strip()) or bool(names & expected)


def apply_local(root, values, existing, address, dry_run=False, wipe=False):
    mode = values['deployment.mode']
    keys = set(required(mode))
    if mode == 'megaui':
        keys.update(WEB_SECRETS.values())
    explicit = {k: v for k, v in values.items() if k in keys and v is not None}
    return ensure_project_secrets(
        root,
        mode,
        explicit,
        existing=existing,
        pgdata=values.get('paths.postgres_dir'),
        dry_run=dry_run,
        address=address,
        wipe=wipe,
        rustfs=values.get('paths.rustfs_dir'),
    )


def prepare(root, values, existing, address, dry_run=False, wipe=False):
    existing = existing or retained(values.get('paths.postgres_dir')) or retained(values.get('paths.rustfs_dir'))
    return apply_local(root, values, existing, address, dry_run=dry_run, wipe=wipe)


def _resolve_compose_string(value):
    """Resolve Compose $$ escapes and reject any unescaped $ interpolation."""
    if not isinstance(value, str):
        raise Refusal('INVALID_SERVICE_ENV')
    out = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch == '$':
            if i + 1 < n and value[i + 1] == '$':
                out.append('$')
                i += 2
                continue
            raise Refusal('CREDENTIAL_CONFLICT')
        out.append(ch)
        i += 1
    return ''.join(out)


def _verify_compose_env_paths(compose_doc, expected_root, expected_services, *, check_project_label=False):
    """Verify Compose service env_file paths escape literal $ and resolve strictly to expected_root."""
    if not isinstance(compose_doc, dict):
        raise Refusal('INVALID_SERVICE_ENV')
    services = compose_doc.get('services')
    if not isinstance(services, dict):
        raise Refusal('INVALID_SERVICE_ENV')
    expected_dir = Path(os.path.abspath(os.fspath(expected_root)))
    expected_set = set(expected_services)
    for svc_name, svc_spec in services.items():
        if not isinstance(svc_spec, dict):
            raise Refusal('INVALID_SERVICE_ENV')
        env_files = svc_spec.get('env_file')
        if svc_name not in expected_set:
            if env_files:
                raise Refusal('CREDENTIAL_CONFLICT')
            continue
        if not isinstance(env_files, list) or len(env_files) != 1 or not isinstance(env_files[0], dict):
            raise Refusal('INVALID_SERVICE_ENV')
        entry = env_files[0]
        if entry.get('format') != 'raw' or not isinstance(entry.get('path'), str):
            raise Refusal('INVALID_SERVICE_ENV')
        resolved_path = _resolve_compose_string(entry['path'])
        expected_path = str(expected_dir / (svc_name + '.env'))
        if resolved_path != expected_path or Path(os.path.abspath(resolved_path)).parent != expected_dir:
            raise Refusal('CREDENTIAL_CONFLICT')
        if check_project_label:
            labels = svc_spec.get('labels')
            if isinstance(labels, dict) and 'com.mega2.project' in labels:
                proj_label = _resolve_compose_string(str(labels['com.mega2.project']))
                if proj_label != expected_dir.name:
                    raise Refusal('CREDENTIAL_CONFLICT')


def render(root, model, env, values):
    from . import compose_gen
    try:
        return compose_gen.secure_compose(model, root, env)
    except compose_gen.ConfigError as exc:
        raise Refusal(exc.code) from exc


def _disabled_web_secret_keys(source, values):
    """Identify optional web secrets explicitly disabled by provider configuration."""
    disabled = set()
    src = source if isinstance(source, dict) else {}

    def _has_explicit(key, option):
        return bool(values.get(option) or (src.get(key) or '').replace('$$', '$'))

    is_full_web_env = any(k in src for k in ('EMAIL_PROVIDER', 'APP_BASE_URL', 'DATABASE_URL'))
    if 'EMAIL_PROVIDER' in src:
        provider = str(src.get('EMAIL_PROVIDER') or '').strip().lower()
        if provider == 'test':
            if not _has_explicit('SMTP_PASS', 'megaui.smtp_password'):
                disabled.add('SMTP_PASS')
            if not _has_explicit('RESEND_API_KEY', 'megaui.resend_key'):
                disabled.add('RESEND_API_KEY')
        elif provider == 'smtp':
            if not _has_explicit('RESEND_API_KEY', 'megaui.resend_key'):
                disabled.add('RESEND_API_KEY')
            if not str(src.get('SMTP_USER') or '').strip() and not _has_explicit('SMTP_PASS', 'megaui.smtp_password'):
                disabled.add('SMTP_PASS')
        elif provider == 'resend':
            if not _has_explicit('SMTP_PASS', 'megaui.smtp_password'):
                disabled.add('SMTP_PASS')
    elif 'SMTP_USER' in src and not str(src.get('SMTP_USER') or '').strip():
        if not _has_explicit('SMTP_PASS', 'megaui.smtp_password'):
            disabled.add('SMTP_PASS')

    for secret_key, option_key, indicator_key in (
        ('GOOGLE_CLIENT_SECRET', 'megaui.google_secret', 'GOOGLE_CLIENT_ID'),
        ('GITHUB_CLIENT_SECRET', 'megaui.github_secret', 'GITHUB_CLIENT_ID'),
        ('AI_API_KEY', 'ai.api_key', 'AI_BASE_URL'),
    ):
        if _has_explicit(secret_key, option_key):
            continue
        if (indicator_key in src or is_full_web_env) and not str(src.get(indicator_key) or '').strip():
            disabled.add(secret_key)
    return disabled


def _with_web_secrets(model, env, values):
    env_copy = {name: dict(data) for name, data in env.items()}
    if 'megaui-next' in env_copy:
        web = env_copy['megaui-next']
        source = ((model.get('services') or {}).get('megaui-next', {}).get('environment') or {})
        disabled = _disabled_web_secret_keys(source, values)
        for key, option in WEB_SECRETS.items():
            if key in disabled:
                web.pop(key, None)
                continue
            # Compose config emits literal dollar signs as pairs for re-interpolation.
            explicit = values.get(option)
            if not explicit:
                explicit = (source.get(key) or '').replace('$$', '$')
            value = explicit or web.get(key)
            if value:
                web[key] = checked(value)
    return env_copy


def _commit_model_tx(root, model, env, values, dest=None, *, retire=(), publish_all=False,
                     check_project_label=True):
    root = Path(root)
    target_compose = Path(dest) if dest is not None else (root / 'deploy-local.compose.yml')
    env_copy = _with_web_secrets(model, env, values)
    result = render(root, model, env_copy, values)
    _verify_compose_env_paths(result, root, set(env_copy), check_project_label=check_project_label)
    compose_text = json.dumps(result, ensure_ascii=False, indent=2) + '\n'

    _assert_safe_path(target_compose.parent)
    _assert_safe_path(target_compose)
    if target_compose.parent != root and not target_compose.parent.is_dir():
        raise FileNotFoundError(target_compose.parent)

    root_existed = os.path.lexists(root)
    if publish_all:
        services_to_publish = env_copy
        services_to_retire = set(retire)
    else:
        services_to_publish = {'megaui-next': env_copy['megaui-next']} if 'megaui-next' in env_copy else {}
        services_to_retire = set()

    prev_envs = {}
    for svc in sorted(set(services_to_publish) | services_to_retire):
        svc_path = root / (svc + '.env')
        _assert_safe_path(svc_path)
        prev_envs[svc] = read_private(svc_path) if (root_existed and os.path.lexists(svc_path)) else None

    prev_compose = None
    prev_compose_mode = 0o600
    if os.path.lexists(target_compose):
        prev_compose = read_regular_text(target_compose)
        prev_compose_mode = stat.S_IMODE(target_compose.lstat().st_mode)

    try:
        if services_to_publish or services_to_retire:
            publish(root, services_to_publish, retire=services_to_retire)
        else:
            private_root(root, create=True)
        atomic_write(target_compose, compose_text)
    except BaseException:
        try:
            if prev_compose is None:
                target_compose.unlink(missing_ok=True)
            else:
                _restore_file(target_compose, prev_compose, prev_compose_mode)
        except BaseException:
            pass
        for svc, prev_text in prev_envs.items():
            svc_path = root / (svc + '.env')
            try:
                if prev_text is None:
                    svc_path.unlink(missing_ok=True)
                else:
                    _restore_file(svc_path, prev_text, 0o600)
            except BaseException:
                pass
        if os.path.lexists(root):
            try:
                sync_dir(root)
            except BaseException:
                pass
            if not root_existed:
                try:
                    root.rmdir()
                except BaseException:
                    pass
        raise
    return target_compose


def write_model(root, model, env, values, dest=None, *, check_project_label=True):
    return _commit_model_tx(
        root,
        model,
        env,
        values,
        dest=dest,
        publish_all=False,
        check_project_label=check_project_label,
    )


def _retained_bind_target(host_path, rel_subpath=None, *, missing_root_is_retained=False):
    if (not rel_subpath or rel_subpath == '.') and not missing_root_is_retained:
        return retained(host_path)
    cur = Path(host_path)
    try:
        info = cur.lstat()
    except FileNotFoundError:
        return missing_root_is_retained
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        raise Refusal('UNSAFE_BIND')
    if not stat.S_ISDIR(info.st_mode):
        return True
    if not rel_subpath or rel_subpath == '.':
        try:
            return any(cur.iterdir())
        except OSError:
            return True
    parts = Path(rel_subpath).parts
    if any(p in ('', '.', '..') for p in parts):
        return True
    for part in parts[:-1]:
        cur = cur / part
        try:
            info = cur.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode):
            raise Refusal('UNSAFE_BIND')
        if not stat.S_ISDIR(info.st_mode):
            return True
    return retained(cur / parts[-1])


def _extract_mount_volume_subpath(mount):
    """Return (valid, vol_subpath) for Compose long-form mount volume.subpath."""
    if 'volume' not in mount or mount['volume'] is None:
        return True, None
    if mount.get('type') != 'volume':
        return False, None
    vol_opts = mount['volume']
    if not isinstance(vol_opts, dict):
        return False, None
    if 'subpath' not in vol_opts or vol_opts['subpath'] is None:
        return True, None
    raw_subpath = vol_opts['subpath']
    if not isinstance(raw_subpath, str):
        return False, None
    if not raw_subpath or re.search(r'[\x00-\x1f\x7f-\x9f]', raw_subpath) or '\\' in raw_subpath:
        return False, None
    decoded = _resolve_compose_string(raw_subpath)
    if not decoded or not decoded.strip() or re.search(r'[\x00-\x1f\x7f-\x9f]', decoded):
        return False, None
    if decoded.startswith('/') or posixpath.isabs(decoded):
        return False, None
    trimmed = decoded.rstrip('/')
    if not trimmed:
        return False, None
    parts = trimmed.split('/')
    if any(part in ('', '.', '..') for part in parts):
        return False, None
    return True, trimmed


def _resolve_bind_subpath(base_path, vol_subpath):
    """Resolve validated vol_subpath under base_path without crossing symlinks."""
    cur = Path(base_path)
    try:
        info = cur.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise Refusal('UNSAFE_BIND')
    if not stat.S_ISDIR(info.st_mode):
        return None
    if not vol_subpath:
        return cur
    for part in vol_subpath.split('/'):
        if part in ('', '.', '..'):
            return None
        cur = cur / part
        try:
            info = cur.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode):
            raise Refusal('UNSAFE_BIND')
        if not stat.S_ISDIR(info.st_mode):
            return None
    return cur


def _volume_spec_retained(vol_spec, rel_subpath=None, vol_subpath=None):
    if vol_spec is None:
        return False
    if not isinstance(vol_spec, dict):
        return True
    if vol_spec.get('external'):
        return True
    driver = vol_spec.get('driver')
    if driver is not None and (not isinstance(driver, str) or driver not in ('', 'local')):
        return True
    driver_opts = vol_spec.get('driver_opts')
    if driver_opts is None:
        return False
    if not isinstance(driver_opts, dict):
        return True
    if not driver_opts:
        return False
    opts = {str(k).lower(): v for k, v in driver_opts.items()}
    opt_type = str(opts.get('type') or '').strip().lower()
    opt_o = str(opts.get('o') or '').strip().lower()
    o_tokens = {tok.strip() for tok in opt_o.split(',') if tok.strip()}
    device = opts.get('device')
    bind_like = bool(o_tokens & {'bind', 'rbind'})
    if opt_type == 'tmpfs' and not bind_like:
        return vol_subpath is not None
    if opt_type not in ('', 'none') or not bind_like:
        return True
    if not isinstance(device, str) or not device or '\x00' in device:
        return True
    device = _resolve_compose_string(device)
    if opt_type in ('nfs', 'nfs4', 'cifs', 'smb', 'smb3') or device.startswith('//') or ':' in device.split('/', 1)[0]:
        return True
    if not os.path.isabs(device):
        return True
    effective_device = _resolve_bind_subpath(device, vol_subpath)
    if effective_device is None:
        return True
    return _retained_bind_target(effective_device, rel_subpath=rel_subpath, missing_root_is_retained=True)


DATA_MOUNT_SERVICES = (
    ('postgres', None),
    ('rustfs', None),
    ('redis', '/data'),
    ('mega2', '/var/lib/mega2'),
)


def _mount_rel_subpath(raw_target, prefix):
    if not isinstance(raw_target, str):
        return False, None
    stripped = raw_target.strip()
    if not stripped:
        return False, None
    decoded = _resolve_compose_string(stripped)
    target = posixpath.normpath(decoded)
    while target.startswith('//'):
        target = target[1:]
    if target == prefix or target.startswith(prefix + '/'):
        return True, None
    if target == '/' or prefix.startswith(target + '/'):
        return True, posixpath.relpath(prefix, target)
    return False, None


def retained_mounts(model, values=None):
    vals = values or {}
    if not isinstance(model, dict):
        return False
    top_volumes = model.get('volumes') or {}
    if not isinstance(top_volumes, dict):
        return True
    for service, target_prefix in DATA_MOUNT_SERVICES:
        if service == 'postgres' and vals.get('database.mode') == 'external':
            continue
        svc_spec = (model.get('services') or {}).get(service)
        if not isinstance(svc_spec, dict):
            continue
        for mount in svc_spec.get('volumes') or []:
            if isinstance(mount, dict):
                if target_prefix is not None:
                    matched, rel_subpath = _mount_rel_subpath(mount.get('target'), target_prefix)
                    if not matched:
                        continue
                else:
                    rel_subpath = None
                subpath_ok, vol_subpath = _extract_mount_volume_subpath(mount)
                if not subpath_ok:
                    return True
                mtype = mount.get('type')
                src = mount.get('source')
                if mtype == 'bind':
                    if not src or _retained_bind_target(_resolve_compose_string(src), rel_subpath=rel_subpath):
                        return True
                elif mtype == 'volume':
                    if isinstance(src, str) and src:
                        decoded_src = _resolve_compose_string(src)
                        vol_key = decoded_src if decoded_src in top_volumes else decoded_src.strip()
                        if vol_key in top_volumes:
                            if _volume_spec_retained(top_volumes[vol_key], rel_subpath=rel_subpath, vol_subpath=vol_subpath):
                                return True
                        elif vol_subpath is not None:
                            return True
                    elif vol_subpath is not None:
                        return True
                elif mtype in ('npipe', 'cluster', 'image'):
                    return True
                elif mtype != 'tmpfs' and src and _retained_bind_target(_resolve_compose_string(src), rel_subpath=rel_subpath):
                    return True
            elif isinstance(mount, str) and ':' in mount:
                parts = mount.split(':', 2)
                src = parts[0]
                if target_prefix is not None:
                    raw_target = parts[1] if len(parts) >= 2 else ''
                    matched, rel_subpath = _mount_rel_subpath(raw_target, target_prefix)
                    if not matched:
                        continue
                else:
                    rel_subpath = None
                if not src:
                    return True
                decoded_src = _resolve_compose_string(src)
                if '/' in decoded_src or decoded_src.startswith('.'):
                    if _retained_bind_target(decoded_src, rel_subpath=rel_subpath):
                        return True
                elif src in top_volumes or decoded_src in top_volumes:
                    vol_key = src if src in top_volumes else decoded_src
                    if _volume_spec_retained(top_volumes[vol_key], rel_subpath=rel_subpath):
                        return True
    return False


def _external_spec_name(vol_key, vol_spec):
    explicit_name = vol_spec.get('name') if isinstance(vol_spec, dict) else None
    if isinstance(explicit_name, str) and explicit_name.strip():
        return explicit_name.strip()
    ext = vol_spec.get('external') if isinstance(vol_spec, dict) else None
    if isinstance(ext, dict):
        ext_name = ext.get('name')
        if isinstance(ext_name, str) and ext_name.strip():
            return ext_name.strip()
    return str(vol_key).strip()


def _external_volume_names(model):
    if not isinstance(model, dict):
        return set()
    names = set()
    top_volumes = model.get('volumes') or {}
    if isinstance(top_volumes, dict):
        for vol_key, vol_spec in top_volumes.items():
            if isinstance(vol_spec, dict) and vol_spec.get('external'):
                name = _external_spec_name(vol_key, vol_spec)
                if name:
                    names.add(name)
    services = model.get('services') or {}
    if isinstance(services, dict):
        for svc_spec in services.values():
            if not isinstance(svc_spec, dict):
                continue
            for mount in svc_spec.get('volumes') or []:
                if isinstance(mount, dict) and mount.get('type') == 'volume':
                    src = mount.get('source')
                    if isinstance(src, str) and src.strip():
                        vol_key = src if (isinstance(top_volumes, dict) and src in top_volumes) else src.strip()
                        vol_spec = top_volumes.get(vol_key) if isinstance(top_volumes, dict) else None
                        if mount.get('external') or (isinstance(vol_spec, dict) and vol_spec.get('external')):
                            name = _external_spec_name(vol_key, vol_spec)
                            if name:
                                names.add(name)
                elif isinstance(mount, str) and ':' in mount:
                    src = mount.split(':', 1)[0]
                    if isinstance(top_volumes, dict) and src in top_volumes:
                        vol_spec = top_volumes[src]
                        if isinstance(vol_spec, dict) and vol_spec.get('external'):
                            name = _external_spec_name(src, vol_spec)
                            if name:
                                names.add(name)
    return names


def _assert_wipe_allowed(model, has_retained_bind):
    if has_retained_bind or _external_volume_names(model):
        raise Refusal('UNMANAGED_VOLUME')


def stage_wipe(args):
    stage_root, mode, address, pgdata, rustfs, source, dest = args
    stage_path = Path(stage_root)
    values = {'deployment.mode': 'megaui' if mode == 'megaui' else 'storage-only',
              'paths.postgres_dir': pgdata, 'paths.rustfs_dir': rustfs}
    model = json.loads(read_regular_text(source))
    _assert_wipe_allowed(model, retained(pgdata) or retained(rustfs) or retained_mounts(model, values))
    env = ensure_project_secrets(
        stage_path,
        values['deployment.mode'],
        {},
        existing=False,
        pgdata=pgdata,
        dry_run=True,
        address=address,
        wipe=True,
        rustfs=rustfs,
    )
    retire = MANAGED_ENV_SERVICES - set(env)
    _commit_model_tx(
        stage_path,
        model,
        env,
        values,
        dest=dest,
        retire=retire,
        publish_all=True,
        check_project_label=False,
    )


def check_wiped(args):
    if not args or len(args) > 2:
        raise Refusal('UNKNOWN_ARGUMENT')
    project = args[0]
    model = json.loads(read_regular_text(args[1])) if len(args) == 2 and args[1] else None
    if inspect_volumes(project, model=model):
        raise Refusal('UNMANAGED_VOLUME')


def _wizard_context(args):
    root, mode, address, action, pgdata, rustfs, source, *rest = args
    if len(rest) > 1 or action not in ('create', 'keep', 'wipe'):
        raise Refusal('UNKNOWN_ARGUMENT' if len(rest) > 1 else 'INVALID_ACTION')
    dest = rest[0] if rest else None
    root = Path(root)
    values = {'deployment.mode': 'megaui' if mode == 'megaui' else 'storage-only',
              'paths.postgres_dir': pgdata, 'paths.rustfs_dir': rustfs}
    wipe = (action == 'wipe')
    model = json.loads(read_regular_text(source)) if source else None
    has_retained_bind = retained(pgdata) or retained(rustfs) or (bool(model) and retained_mounts(model, values))
    return root, mode, address, action, values, wipe, model, has_retained_bind, dest


def _assert_managed_storage(root, model, has_retained_bind, wipe=False, mode=None):
    if wipe:
        _assert_wipe_allowed(model, has_retained_bind)
        return {}
    saved = saved_values(root) if root.exists() else {}
    env_present = any(root.glob('*.env')) if root.exists() else False
    existing_volumes = inspect_volumes(root.name, model=model) or has_retained_bind
    volume_bound = required('storage-only')
    if existing_volumes or has_retained_bind or saved or env_present:
        if set(volume_bound) - saved.keys():
            raise Refusal('UNMANAGED_VOLUME')
        _assert_complete_service_envs(root, 'storage-only')
    _assert_complete_recorded_megaui(root, mode, saved)
    _assert_saved_db_dsns(root, saved)
    return saved


def preflight(args):
    """Refuse unmanaged volumes or unsafe credential files without writing secrets."""
    root, _mode, address, _action, _values, wipe, model, has_retained_bind, dest = _wizard_context(args)
    _validate_live_files(root, dest=dest)
    pg_dsn('probe', 'mega2', address)
    _assert_managed_storage(root, model, has_retained_bind, wipe=wipe, mode=_values['deployment.mode'])


def _stage_digests(stage_path, services, candidate_path):
    env_sha256 = {}
    for svc in sorted(services):
        raw_bytes = read_private_bytes(stage_path / (svc + '.env'))
        env_sha256[svc] = hashlib.sha256(raw_bytes).hexdigest()
    return (
        env_sha256,
        hashlib.sha256(read_private_bytes(stage_path / 'live-compose.json')).hexdigest(),
        hashlib.sha256(read_private_bytes(candidate_path)).hexdigest(),
    )


def _verify_staged_candidate(stage_path, root, model, values, address, wipe, saved, dest,
                             *, require_dest_is_candidate=True):
    mode = values['deployment.mode']
    needed = required(mode)
    expected_services = set(service_env(mode, {k: 'probe' for k in needed}, address))
    for extra in sorted(MANAGED_ENV_SERVICES - expected_services):
        if os.path.lexists(stage_path / (extra + '.env')):
            raise Refusal('CREDENTIAL_CONFLICT')
    meta_raw = read_private(stage_path / 'stage-meta.json')
    if not meta_raw:
        raise Refusal('INVALID_SERVICE_ENV')
    try:
        meta = json.loads(meta_raw)
    except ValueError as exc:
        raise Refusal('INVALID_SERVICE_ENV') from exc
    if not isinstance(meta, dict):
        raise Refusal('INVALID_SERVICE_ENV')
    if meta.get('mode') != mode or meta.get('wipe') is not wipe or meta.get('address') != address:
        raise Refusal('CREDENTIAL_CONFLICT')
    meta_services = meta.get('services')
    if not isinstance(meta_services, list) or len(meta_services) != len(set(meta_services)) or set(meta_services) != expected_services:
        raise Refusal('INVALID_SERVICE_ENV')
    meta_env_sha = meta.get('env_sha256')
    meta_compose_sha = meta.get('live_compose_sha256')
    meta_stage_sha = meta.get('stage_compose_sha256')
    meta_stage_path = meta.get('stage_compose_path')
    if (not isinstance(meta_env_sha, dict) or not isinstance(meta_compose_sha, str)
            or not isinstance(meta_stage_sha, str) or not meta_stage_sha
            or not isinstance(meta_stage_path, str) or not meta_stage_path):
        raise Refusal('INVALID_SERVICE_ENV')

    _assert_safe_path(dest)
    dest_abs = str(Path(os.path.abspath(os.fspath(dest))))
    if require_dest_is_candidate and dest_abs != meta_stage_path:
        raise Refusal('CREDENTIAL_CONFLICT')
    candidate_path = Path(dest) if dest_abs == meta_stage_path else Path(meta_stage_path)

    live_compose_bytes = read_private_bytes(stage_path / 'live-compose.json')
    if not live_compose_bytes:
        raise Refusal('INVALID_SERVICE_ENV')
    stage_compose_bytes = read_private_bytes(candidate_path)
    if not stage_compose_bytes:
        raise Refusal('INVALID_SERVICE_ENV')

    staged_env = {}
    raw_by_service = {}
    for svc in sorted(expected_services):
        svc_path = stage_path / (svc + '.env')
        if not os.path.lexists(svc_path):
            raise Refusal('INVALID_SERVICE_ENV')
        raw_bytes = read_private_bytes(svc_path)
        if not raw_bytes:
            raise Refusal('INVALID_SERVICE_ENV')
        pairs = read_env(svc_path)
        if not pairs:
            raise Refusal('INVALID_SERVICE_ENV')
        raw_by_service[svc] = raw_bytes
        staged_env[svc] = pairs

    cand_values = {}
    for svc in sorted(expected_services):
        mapping = BINDINGS.get(svc, {})
        for env_key, opt_key in mapping.items():
            if opt_key in needed and env_key not in staged_env[svc]:
                raise Refusal('INVALID_SERVICE_ENV')
            if env_key in staged_env[svc]:
                val = checked(staged_env[svc][env_key])
                if cand_values.setdefault(opt_key, val) != val:
                    raise Refusal('CREDENTIAL_CONFLICT')
    if set(needed) - cand_values.keys():
        raise Refusal('INVALID_SERVICE_ENV')

    if not wipe and saved:
        source_env = ((model.get('services') or {}).get('megaui-next', {}).get('environment') or {})
        disabled_web = _disabled_web_secret_keys(source_env, values) if mode == 'megaui' else set()
        for opt_key, saved_val in saved.items():
            if opt_key in needed and cand_values.get(opt_key) != saved_val:
                raise Refusal('CREDENTIAL_CONFLICT')
            if mode == 'megaui' and opt_key in WEB_SECRETS.values():
                env_key = next(k for k, v in WEB_SECRETS.items() if v == opt_key)
                if env_key in disabled_web:
                    continue
                explicit_val = values.get(opt_key) or (source_env.get(env_key) or '').replace('$$', '$')
                if not explicit_val and cand_values.get(opt_key) != saved_val:
                    raise Refusal('CREDENTIAL_CONFLICT')

    expected_env = _with_web_secrets(model, service_env(mode, cand_values, address), values)
    if set(staged_env) != set(expected_env):
        raise Refusal('INVALID_SERVICE_ENV')
    for svc in sorted(expected_services):
        if staged_env[svc] != expected_env[svc]:
            if set(expected_env[svc]) - set(staged_env[svc]):
                raise Refusal('INVALID_SERVICE_ENV')
            raise Refusal('CREDENTIAL_CONFLICT')
        if meta_env_sha.get(svc) != hashlib.sha256(raw_by_service[svc]).hexdigest():
            raise Refusal('CREDENTIAL_CONFLICT')

    if hashlib.sha256(stage_compose_bytes).hexdigest() != meta_stage_sha:
        raise Refusal('CREDENTIAL_CONFLICT')
    try:
        parsed_stage_compose = json.loads(stage_compose_bytes.decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise Refusal('INVALID_SERVICE_ENV') from exc
    if parsed_stage_compose != render(stage_path, model, staged_env, values):
        raise Refusal('CREDENTIAL_CONFLICT')
    _verify_compose_env_paths(parsed_stage_compose, stage_path, expected_services, check_project_label=False)

    if hashlib.sha256(live_compose_bytes).hexdigest() != meta_compose_sha:
        raise Refusal('CREDENTIAL_CONFLICT')
    try:
        live_compose_text = live_compose_bytes.decode('utf-8')
        parsed_live_compose = json.loads(live_compose_text)
    except (UnicodeDecodeError, ValueError) as exc:
        raise Refusal('INVALID_SERVICE_ENV') from exc
    if parsed_live_compose != render(root, model, staged_env, values):
        raise Refusal('CREDENTIAL_CONFLICT')
    _verify_compose_env_paths(parsed_live_compose, root, expected_services, check_project_label=True)
    return staged_env, live_compose_text


def stage_candidate(args):
    if len(args) != 9:
        raise Refusal('UNKNOWN_ARGUMENT')
    root, _mode, address, _action, values, wipe, model, has_retained_bind, dest = _wizard_context(args[:8])
    if model is None or not dest:
        raise Refusal('UNKNOWN_ARGUMENT')
    stage_path = Path(args[8])
    _validate_live_files(root, dest=dest)
    private_root(stage_path, create=True)
    if wipe:
        _assert_wipe_allowed(model, has_retained_bind)
        existing_volumes = False
    else:
        existing_volumes = inspect_volumes(root.name, model=model) or has_retained_bind
    env = ensure_project_secrets(
        root,
        values['deployment.mode'],
        {},
        existing=existing_volumes,
        pgdata=values.get('paths.postgres_dir'),
        dry_run=True,
        address=address,
        wipe=wipe,
        rustfs=values.get('paths.rustfs_dir'),
    )
    env_full = _with_web_secrets(model, env, values)
    publish(stage_path, env_full, retire=(MANAGED_ENV_SERVICES - set(env_full)))
    stage_compose = render(stage_path, model, env_full, values)
    _verify_compose_env_paths(stage_compose, stage_path, set(env_full), check_project_label=False)
    stage_compose_text = json.dumps(stage_compose, ensure_ascii=False, indent=2) + '\n'
    atomic_write(dest, stage_compose_text)
    live_compose = render(root, model, env_full, values)
    _verify_compose_env_paths(live_compose, root, set(env_full), check_project_label=True)
    live_compose_text = json.dumps(live_compose, ensure_ascii=False, indent=2) + '\n'
    atomic_write(stage_path / 'live-compose.json', live_compose_text)
    env_sha256, live_compose_sha256, stage_compose_sha256 = _stage_digests(
        stage_path, env_full, dest
    )
    meta = {
        'mode': values['deployment.mode'],
        'wipe': wipe,
        'address': address,
        'services': sorted(env_full),
        'env_sha256': env_sha256,
        'live_compose_sha256': live_compose_sha256,
        'stage_compose_sha256': stage_compose_sha256,
        'stage_compose_path': str(Path(os.path.abspath(os.fspath(dest)))),
    }
    atomic_write(stage_path / 'stage-meta.json', json.dumps(meta, ensure_ascii=False) + '\n')


def _run_staged_verification(args, *, check_existing_volumes, require_dest_is_candidate=True):
    if len(args) != 9:
        raise Refusal('UNKNOWN_ARGUMENT')
    root, _mode, address, _action, values, wipe, model, has_retained_bind, dest = _wizard_context(args[:8])
    if model is None or not dest:
        raise Refusal('UNKNOWN_ARGUMENT')
    stage_path = Path(args[8])
    private_root(stage_path, create=False)
    _validate_live_files(root, dest=dest)
    if wipe:
        _assert_wipe_allowed(model, has_retained_bind)
        if check_existing_volumes and inspect_volumes(root.name, model=model):
            raise Refusal('UNMANAGED_VOLUME')
        saved = {}
    else:
        saved = _assert_managed_storage(root, model, has_retained_bind, wipe=False, mode=values['deployment.mode'])
    staged_env, live_compose_text = _verify_staged_candidate(
        stage_path,
        root,
        model,
        values,
        address,
        wipe,
        saved,
        dest,
        require_dest_is_candidate=require_dest_is_candidate,
    )
    return root, dest, wipe, staged_env, live_compose_text


def verify_staged(args):
    _run_staged_verification(args, check_existing_volumes=False, require_dest_is_candidate=True)


def commit_staged(args):
    root, dest, wipe, staged_env, live_compose_text = _run_staged_verification(
        args, check_existing_volumes=True, require_dest_is_candidate=False
    )
    retire = (MANAGED_ENV_SERVICES - set(staged_env)) if wipe else ()
    publish(root, staged_env, retire=retire)
    atomic_write(dest, live_compose_text)


def wizard(args):
    root, _mode, address, _action, values, wipe, model, has_retained_bind, dest = _wizard_context(args)
    if wipe:
        _assert_wipe_allowed(model, has_retained_bind)
        if inspect_volumes(root.name, model=model):
            raise Refusal('UNMANAGED_VOLUME')
        existing_volumes = False
    else:
        existing_volumes = inspect_volumes(root.name, model=model) or has_retained_bind
    if model is None:
        prepare(root, values, existing_volumes, address, wipe=wipe)
        return
    env = prepare(root, values, existing_volumes, address, dry_run=True, wipe=wipe)
    retire = (MANAGED_ENV_SERVICES - set(env)) if wipe else ()
    _commit_model_tx(root, model, env, values, dest=dest, retire=retire, publish_all=True)


def main(args):
    try:
        if not args:
            raise Refusal('UNKNOWN_ARGUMENT')
        if args[0] == 'wizard':
            wizard(args[1:])
        elif args[0] == 'preflight':
            preflight(args[1:])
        elif args[0] == 'stage':
            stage_wipe(args[1:])
        elif args[0] == 'stage-candidate':
            stage_candidate(args[1:])
        elif args[0] == 'verify-staged':
            verify_staged(args[1:])
        elif args[0] == 'commit-staged':
            commit_staged(args[1:])
        elif args[0] == 'check-wiped':
            check_wiped(args[1:])
        else:
            raise Refusal('UNKNOWN_ARGUMENT')
    except Refusal as exc:
        print(json.dumps({'error': {'code': exc.code}}), file=sys.stderr)
        return 2
    except Exception:
        print(json.dumps({'error': {'code': 'CREDENTIAL_OPERATION_FAILED'}}), file=sys.stderr)
        return 2
    return 0
