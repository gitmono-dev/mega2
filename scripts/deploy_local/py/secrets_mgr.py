"""Project credentials. Call mutation functions under the project's install lock."""
import base64
import contextlib
import copy
import errno
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import posixpath
import re
import secrets
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import unicodedata
from urllib.parse import parse_qsl, quote, unquote, urlsplit, urlunsplit


class Refusal(ValueError):
    def __init__(self, code, message=None, key=None):
        self.code = code
        self.message = message
        self.key = key
        super().__init__(f'{code}: {message}' if message else code)


def checked(value):
    if not isinstance(value, str) or not value or re.search(r'[\x00-\x1f\x7f-\x9f]', value):
        raise Refusal('INVALID_SECRET')
    return value


def project_dir(deploy_dir, project):
    if not re.fullmatch('[a-z0-9][a-z0-9_.-]{0,62}', project):
        raise Refusal('INVALID_PROJECT')
    return Path(deploy_dir).expanduser().absolute() / 'secrets' / project


def _try_quiet(command):
    try:
        return quiet(command)
    except Refusal:
        return ''


def _probe_quiet(command, *, raise_on_error=False):
    return quiet(command) if raise_on_error else _try_quiet(command)


def _dsn_port(uri):
    try:
        port = uri.port
    except ValueError as exc:
        raise Refusal('INVALID_PG_ADDRESS') from exc
    if port is None:
        return 5432
    if not (1 <= port <= 65535):
        raise Refusal('INVALID_PG_ADDRESS')
    return port


def _collect_compose_up_secrets(values, env_full):
    from . import options_schema as schema

    out = set()
    for key, meta in schema.OPTIONS.items():
        if not meta.get('secret'):
            continue
        val = (values or {}).get(key)
        if not isinstance(val, str) or not val:
            continue
        out.add(val)
        if '://' in val:
            try:
                pw = urlsplit(val).password
                if pw:
                    out.add(pw)
                    out.add(unquote(pw))
            except ValueError:
                pass
    for pairs in (env_full or {}).values():
        if not isinstance(pairs, dict):
            continue
        for key, val in pairs.items():
            if not isinstance(val, str) or not val:
                continue
            if key in SERVICE_KEYS or key == 'POSTGRES_PASSWORD':
                out.add(val)
            if '://' in val:
                try:
                    pw = urlsplit(val).password
                    if pw:
                        out.add(pw)
                        out.add(unquote(pw))
                except ValueError:
                    pass
    return [s for s in sorted(out, key=len, reverse=True) if s]


_COMPOSE_UP_SECRET_KEYS = (
    r'FEISHU_APP_ID|FEISHU_APP_SECRET|ENTERPRISE_OTP_HMAC_KEY|SMTP_PASS|RESEND_API_KEY|'
    r'GOOGLE_CLIENT_SECRET|GITHUB_CLIENT_SECRET|SMS_AUTH_TOKEN|AI_API_KEY|'
    r'megaui\.feishu\.app_id|megaui\.feishu\.app_secret|megaui\.feishu\.otp_hmac_key|'
    r'megaui\.sms\.auth_token|megaui\.smtp_password|megaui\.resend_key|'
    r'megaui\.google_secret|megaui\.github_secret|ai\.api_key'
)
_COMPOSE_UP_KEY_RE = re.compile(
    r'(?:"?(?:' + _COMPOSE_UP_SECRET_KEYS + r')"?(?:\s*:\s*|=))'
    r'("(?:[^"\\]|\\.)*"|\'[^\']*\'|[^\]\s,}]+)'
)
_COMPOSE_UP_URL_RE = re.compile(r'([a-zA-Z][a-zA-Z0-9+.-]*://[^:/@\s]+:)([^@\s]+)(@)')
_COMPOSE_UP_PGPW_RE = re.compile(r'(\bPGPASSWORD=)([^\s\'"]+)')


def _format_compose_up_stderr(raw_err, *, secrets=()):
    if raw_err is None:
        return ''
    secret_list = [s for s in secrets if isinstance(s, str) and s]
    if any(len(s) < 4 for s in secret_list):
        return ''
    if isinstance(raw_err, (bytes, bytearray)):
        text = raw_err.decode('utf-8', errors='replace')
    else:
        text = str(raw_err)
    text = re.sub(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]', '', text)
    raw_secrets = {s for s in secret_list if s != '<redacted>'}
    variants = set()
    for s in raw_secrets:
        variants.add(s)
        if '$' in s:
            variants.add(s.replace('$', '$$'))
    for v in list(variants):
        for esc in (json.dumps(v)[1:-1], json.dumps(v, ensure_ascii=False)[1:-1]):
            if esc:
                variants.add(esc)
    expanded_secrets = sorted(variants, key=len, reverse=True)
    spans = []
    for m in _COMPOSE_UP_URL_RE.finditer(text):
        spans.append((m.start(2), m.end(2)))
    for m in _COMPOSE_UP_PGPW_RE.finditer(text):
        spans.append((m.start(2), m.end(2)))
    for m in _COMPOSE_UP_KEY_RE.finditer(text):
        spans.append((m.start(1), m.end(1)))
    for secret in expanded_secrets:
        start = 0
        while True:
            idx = text.find(secret, start)
            if idx < 0:
                break
            spans.append((idx, idx + len(secret)))
            start = idx + 1
    if spans:
        spans.sort(key=lambda item: (item[0], -item[1]))
        merged = []
        for s_idx, e_idx in spans:
            if merged and s_idx <= merged[-1][1]:
                if e_idx > merged[-1][1]:
                    merged[-1] = (merged[-1][0], e_idx)
            else:
                merged.append((s_idx, e_idx))
        out = []
        pos = 0
        for s_idx, e_idx in merged:
            out.append(text[pos:s_idx])
            out.append('<redacted>')
            pos = e_idx
        out.append(text[pos:])
        text = ''.join(out)
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return ''
    tail = '\n'.join(lines[-20:])
    if len(tail) > 2048:
        tail = '...\n' + tail[-2048:]
    return tail


def _compose_yaml_project_name(compose_file):
    if not compose_file:
        return None
    p = Path(str(compose_file))
    try:
        _assert_safe_path(p)
        if not p.is_file():
            return None
        text = read_regular_text(p)
    except Refusal:
        return None
    if text.lstrip().startswith('{'):
        try:
            doc = json.loads(text)
        except ValueError:
            return None
        name = doc.get('name') if isinstance(doc, dict) else None
        if isinstance(name, str) and re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,62}', name):
            return name
        return None
    for line in text.splitlines():
        if not line or line[0].isspace() or line.lstrip().startswith('#'):
            continue
        clean = _strip_yaml_comment(line).strip()
        if clean.startswith('name:'):
            raw = clean.split(':', 1)[1].strip().strip('"').strip("'")
            if re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,62}', raw):
                return raw
            return None
    return None


def _dl_project_has_disk_state(deploy_dir_path, proj):
    sec = Path(deploy_dir_path) / 'secrets' / proj
    state_files = (
        'deploy-local.compose.yml', 'scope-labels.yml', 'gateway.json',
        'test-account.json', 'ca/ca.crt', '.mega2-scope.json', '.generation.json',
        'postgres-password', 'rustfs-access', 'rustfs-secret', 'push-token',
        'admin-token', 'auth-secret', 'collab-token', 'mail-token',
    )
    if sec.exists() and sec.is_dir() and not sec.is_symlink():
        for rel in state_files:
            cand = sec / rel
            if os.path.lexists(cand):
                return True
        if any(True for _ in sec.glob('*.env')):
            return True
    return False


def _dl_project_has_state(deploy_dir_path, proj, use_docker, docker_vol_names, *, raise_on_error=False):
    if _dl_project_has_disk_state(deploy_dir_path, proj):
        return True
    if use_docker:
        if _probe_quiet(['docker', 'ps', '-aq', '--filter', f'label=com.docker.compose.project={proj}'], raise_on_error=raise_on_error).strip():
            return True
        if _probe_quiet(['docker', 'volume', 'ls', '-q', '--filter', f'label=com.docker.compose.project={proj}'], raise_on_error=raise_on_error).strip():
            return True
        expected_vols = {f'{proj}_{v}' for v in PROJECT_VOLUMES}
        if docker_vol_names & expected_vols:
            return True
    return False


def _dl_project_stack_mode(deploy_dir_path, proj, use_docker, *, raise_on_error=False):
    sec = Path(deploy_dir_path) / 'secrets' / proj
    if sec.exists() and sec.is_dir() and not sec.is_symlink():
        from . import compose_gen
        disk_mode = compose_gen.detect_stack_mode(sec)
        if disk_mode in ('megaui', 'storage'):
            return disk_mode
        gen_doc = _read_generation(sec) if os.path.lexists(sec / GENERATION_FILE) else None
        if isinstance(gen_doc, dict) and isinstance(gen_doc.get('files'), list):
            gfiles = set(gen_doc['files'])
            if gfiles & {f'{s}.env' for s in (*MEGAUI_SERVICES, *RETIRED_MEGAUI_ALIASES)}:
                return 'megaui'
            if gfiles & {f'{s}.env' for s in CORE_SERVICES}:
                return 'storage'
        if _has_legacy_megaui_evidence(sec) or any(
            os.path.lexists(sec / f'{s}.env') for s in (*MEGAUI_SERVICES, *RETIRED_MEGAUI_ALIASES)
        ):
            return 'megaui'
        if any(os.path.lexists(sec / f'{s}.env') for s in CORE_SERVICES) or any(
            os.path.lexists(sec / fn) for fn in ('push-token', 'rustfs-secret', 'rustfs-access', 'postgres-password')
        ):
            return 'storage'
        cmp_file = sec / 'deploy-local.compose.yml'
        if os.path.lexists(cmp_file) and not cmp_file.is_symlink():
            try:
                svcs, _, _ = _parse_compose_layers(read_private(cmp_file), allow_base_defaults=False)
                if 'mega2' in svcs:
                    return 'storage'
            except Refusal:
                pass
    if use_docker:
        for svc in ('megaui-next', 'website-next', 'megaui-collab', 'website-db-init'):
            if _probe_quiet([
                'docker', 'ps', '-aq',
                '--filter', f'label=com.docker.compose.project={proj}',
                '--filter', f'label=com.docker.compose.service={svc}',
            ], raise_on_error=raise_on_error).strip():
                return 'megaui'
    if proj in ('mega2-megaui-linux', 'mega2-megaui-macos'):
        return 'megaui'
    if proj in ('mega2-linux', 'mega2-macos'):
        return 'storage'
    if use_docker:
        if _probe_quiet([
            'docker', 'ps', '-aq',
            '--filter', f'label=com.docker.compose.project={proj}',
            '--filter', 'label=com.docker.compose.service=mega2',
        ], raise_on_error=raise_on_error).strip():
            return 'storage'
    return 'unknown'


def resolve_legacy_default_project(state, *, environ=None, require_docker_inventory=False):
    """Align default-project resolution in non-interactive Python flows with the wizard."""
    from . import options_schema as schema

    values = state.get('values') or {}
    provenance = state.get('provenance') or {}
    if provenance.get('deployment.project_name', 'default') != 'default':
        return None
    if values.get('deployment.project_name') != 'mega2':
        return None
    env_map = os.environ if environ is None else environ
    deploy_dir = values.get('deployment.deploy_dir')
    if not deploy_dir:
        return None
    try:
        deploy_dir_path = Path(schema.coerce_value('deployment.deploy_dir', deploy_dir, environ=env_map))
    except schema.ConfigError:
        return None
    mode = values.get('deployment.mode', 'storage-only')
    platform = values.get('deployment.platform', 'linux')
    req_short = 'megaui' if mode == 'megaui' else 'storage'
    yaml_name = _compose_yaml_project_name(values.get('compose.file'))
    if not yaml_name:
        yaml_name = {
            ('linux', 'storage-only'): 'mega2-linux',
            ('linux', 'megaui'): 'mega2-megaui-linux',
            ('macos', 'storage-only'): 'mega2-macos',
            ('macos', 'megaui'): 'mega2-megaui-macos',
        }.get((platform, mode))
    if not yaml_name or yaml_name == 'mega2':
        return None

    legacy_disk_has = _dl_project_has_disk_state(deploy_dir_path, yaml_name)
    unified_disk_has = _dl_project_has_disk_state(deploy_dir_path, 'mega2')
    if not legacy_disk_has and not unified_disk_has and not values.get('deployment.regenerate_secrets'):
        return None
    if not legacy_disk_has and unified_disk_has and not require_docker_inventory:
        unified_disk_mode = _dl_project_stack_mode(deploy_dir_path, 'mega2', False)
        if unified_disk_mode == req_short:
            return None

    sentinel = f'dl06-filter-probe-{os.getpid()}'
    ps_sent = _probe_quiet(
        ['docker', 'ps', '-aq', '--filter', f'label=com.docker.compose.project={sentinel}'],
        raise_on_error=require_docker_inventory,
    ).strip()
    vol_sent = _probe_quiet(
        ['docker', 'volume', 'ls', '-q', '--filter', f'label=com.docker.compose.project={sentinel}'],
        raise_on_error=require_docker_inventory,
    ).strip()
    if require_docker_inventory and (ps_sent or vol_sent):
        raise Refusal('PROBE_FAILED')
    use_docker = not (ps_sent or vol_sent)
    docker_vol_names = set()
    if use_docker:
        raw_vols = _probe_quiet(
            ['docker', 'volume', 'ls', '--format', '{{.Name}}'],
            raise_on_error=require_docker_inventory,
        )
        docker_vol_names = {line.strip() for line in raw_vols.splitlines() if line.strip()}

    has_legacy = _dl_project_has_state(
        deploy_dir_path, yaml_name, use_docker, docker_vol_names, raise_on_error=require_docker_inventory
    )
    has_unified = _dl_project_has_state(
        deploy_dir_path, 'mega2', use_docker, docker_vol_names, raise_on_error=require_docker_inventory
    )
    legacy_mode = (
        _dl_project_stack_mode(deploy_dir_path, yaml_name, use_docker, raise_on_error=require_docker_inventory)
        if has_legacy else 'unknown'
    )
    unified_mode = (
        _dl_project_stack_mode(deploy_dir_path, 'mega2', use_docker, raise_on_error=require_docker_inventory)
        if has_unified else 'unknown'
    )

    selected = 'mega2'
    if not has_legacy and not has_unified:
        selected = 'mega2'
    elif not has_legacy and has_unified:
        if unified_mode == req_short:
            selected = 'mega2'
        elif unified_mode != 'unknown' and unified_mode != req_short:
            selected = yaml_name
        else:
            raise Refusal(
                'AMBIGUOUS_LEGACY_PROJECT',
                f'Existing state for mega2 has unknown stack mode; set deployment.project_name explicitly in {deploy_dir_path}/deploy-state.json.',
                'deployment.project_name',
            )
    elif has_legacy and not has_unified:
        if legacy_mode == req_short:
            selected = yaml_name
        elif legacy_mode != 'unknown' and legacy_mode != req_short:
            selected = 'mega2'
        else:
            raise Refusal(
                'AMBIGUOUS_LEGACY_PROJECT',
                f'Existing state for legacy project {yaml_name} has unknown stack mode; set deployment.project_name explicitly in {deploy_dir_path}/deploy-state.json.',
                'deployment.project_name',
            )
    else:
        if legacy_mode == req_short and unified_mode != 'unknown' and unified_mode != req_short:
            selected = yaml_name
        elif legacy_mode != 'unknown' and legacy_mode != req_short and unified_mode == req_short:
            selected = 'mega2'
        elif legacy_mode != 'unknown' and legacy_mode != req_short and unified_mode != 'unknown' and unified_mode != req_short:
            raise Refusal(
                'STACK_MODE_MISMATCH',
                f'Both {yaml_name} ({legacy_mode}) and mega2 ({unified_mode}) hold a conflicting stack mode against {req_short}.',
                'deployment.project_name',
            )
        else:
            raise Refusal(
                'AMBIGUOUS_LEGACY_PROJECT',
                f'Existing state found across {yaml_name} (mode={legacy_mode}) and mega2 (mode={unified_mode}); set deployment.project_name explicitly in {deploy_dir_path}/deploy-state.json.',
                'deployment.project_name',
            )

    if selected != 'mega2':
        values['deployment.project_name'] = selected
        schema.derive_values(state, environ=env_map, validate_ports=False, require_external_secrets=False)
        require_derived_secrets_dir(values, fill=True)
    return selected


def require_derived_secrets_dir(values, *, fill=True, allow_empty=False):
    """Refuse a resolved paths.secrets_dir that is not the derived project directory."""
    deploy_dir = values.get('deployment.deploy_dir')
    project = values.get('deployment.project_name')
    if not deploy_dir or not project:
        raise Refusal('UNSAFE_PATH')
    expected = project_dir(deploy_dir, project)
    raw = values.get('paths.secrets_dir')
    if (
        values.get('deployment.resume_secrets_rotation')
        and not values.get('deployment.regenerate_secrets')
        and sys._getframe(1).f_globals.get('__name__') == 'deploy_local.py.app'
        and expected.exists()
        and _has_pending_wal(expected)
    ):
        raise Refusal(
            'ROTATION_PENDING',
            'Pending credential rotation WAL found; rerun with --regenerate-secrets and --set deployment.resume_secrets_rotation=true to resume.',
            key='deployment.resume_secrets_rotation',
        )
    if raw in (None, ''):
        if allow_empty:
            return expected
        if fill:
            values['paths.secrets_dir'] = str(expected)
        return expected
    actual = Path(str(raw)).expanduser().absolute()
    if os.path.realpath(actual) != os.path.realpath(expected):
        raise Refusal('UNSAFE_PATH')
    if fill:
        values['paths.secrets_dir'] = str(expected)
    return expected


def _schema():
    from . import options_schema as schema
    return schema


def _assert_safe_path(path):
    schema = _schema()
    try:
        return schema._assert_no_symlink_path(path)
    except schema.ConfigError as exc:
        raise Refusal(exc.code) from exc


def _canonical_path(path):
    """Canonicalize directory components (e.g. macOS /var -> /private/var)."""
    return Path(os.path.realpath(os.path.abspath(os.fspath(path))))


def _canonical_file_path(path):
    """Canonicalize parent directory while preserving the leaf without following leaf symlinks."""
    p = Path(os.path.abspath(os.fspath(path)))
    return _canonical_path(p.parent) / p.name


def _filter_non_managed_env_files(ef_list, root, managed_paths):
    non_managed = []
    for ef_item in ef_list:
        raw_p = ef_item.get('path') if isinstance(ef_item, dict) else ef_item
        if isinstance(raw_p, str) and not re.search(r'\$(?!\$)', raw_p.replace('$$', '')):
            unesc = raw_p.replace('$$', '$')
            cand_p = Path(unesc) if os.path.isabs(unesc) else (root / unesc)
            if _canonical_file_path(cand_p) in managed_paths:
                _assert_safe_path(root)
                _assert_safe_path(cand_p)
                continue
        non_managed.append(ef_item)
    return non_managed


def _is_canonical_service_env_entry(entries, root_canon, svc):
    return (
        len(entries) == 1
        and _canonical_file_path(entries[0][0]) == root_canon / f'{svc}.env'
        and entries[0][1] is True
        and entries[0][3] == 'raw'
    )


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


MAX_CREDENTIAL_FILE_BYTES = 1048576


def _open_regular_raw(path, *, max_size=MAX_CREDENTIAL_FILE_BYTES, binary=False):
    path = Path(path)
    _assert_safe_path(path)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        info = path.lstat()
    except OSError as exc:
        if exc.errno != errno.ENAMETOOLONG:
            raise Refusal('UNSAFE_CREDENTIAL_FILE') from exc
        dfd = None
        try:
            dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_NOFOLLOW', 0))
            info = os.lstat(path.name, dir_fd=dfd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or info.st_size > max_size):
                raise Refusal('UNSAFE_CREDENTIAL_FILE')
            fd = os.open(path.name, flags, dir_fd=dfd)
        except Refusal:
            raise
        except OSError as dir_exc:
            raise Refusal('UNSAFE_CREDENTIAL_FILE') from dir_exc
        finally:
            if dfd is not None:
                os.close(dfd)
    else:
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_size > max_size):
            raise Refusal('UNSAFE_CREDENTIAL_FILE')
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            if exc.errno != errno.ENAMETOOLONG:
                raise Refusal('UNSAFE_CREDENTIAL_FILE') from exc
            dfd = None
            try:
                dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_NOFOLLOW', 0))
                fd = os.open(path.name, flags, dir_fd=dfd)
            except OSError as dir_exc:
                raise Refusal('UNSAFE_CREDENTIAL_FILE') from dir_exc
            finally:
                if dfd is not None:
                    os.close(dfd)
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


def _open_regular_bytes(path, *, max_size=MAX_CREDENTIAL_FILE_BYTES):
    return _open_regular_raw(path, max_size=max_size, binary=True)


def _open_regular(path, max_size=MAX_CREDENTIAL_FILE_BYTES, *, binary=False):
    return _open_regular_raw(path, max_size=max_size, binary=binary)


def read_private_bytes(path, max_size=MAX_CREDENTIAL_FILE_BYTES):
    path = Path(path)
    info, handle = _open_regular_bytes(path, max_size=max_size)
    if stat.S_IMODE(info.st_mode) != 0o600:
        handle.close()
        raise Refusal('UNSAFE_CREDENTIAL_FILE')
    with handle:
        if not os.path.samestat(info, os.fstat(handle.fileno())):
            raise Refusal('CREDENTIAL_CHANGED')
        return handle.read()


def read_private(path, max_size=MAX_CREDENTIAL_FILE_BYTES):
    raw = read_private_bytes(path, max_size=max_size)
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise Refusal('INVALID_SERVICE_ENV') from exc


def read_regular_text(path):
    _info, handle = _open_regular(path, max_size=8 * 1048576)
    with handle:
        return handle.read()


def read_regular_bytes(path):
    _info, handle = _open_regular_bytes(path, max_size=8 * 1048576)
    with handle:
        return handle.read()


def sync_dir(root):
    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


_RESTORE_STAGE_TLS = threading.local()


def _open_stage_fd(parent_dir, filename, flags, mode=0o600):
    path = Path(parent_dir) / filename
    try:
        return os.open(path, flags, mode), path
    except OSError as exc:
        if exc.errno != errno.ENAMETOOLONG:
            raise
        dfd = os.open(parent_dir, os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_NOFOLLOW', 0))
        try:
            return os.open(filename, flags, mode, dir_fd=dfd), path
        finally:
            os.close(dfd)


def _replace_path(src, dst):
    src_p, dst_p = Path(src), Path(dst)
    try:
        os.replace(src_p, dst_p)
    except OSError as exc:
        if exc.errno != errno.ENAMETOOLONG:
            raise
        sfd = os.open(src_p.parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_NOFOLLOW', 0))
        try:
            dfd = os.open(dst_p.parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_NOFOLLOW', 0))
            try:
                os.replace(src_p.name, dst_p.name, src_dir_fd=sfd, dst_dir_fd=dfd)
            finally:
                os.close(dfd)
        finally:
            os.close(sfd)


def _unlink_path(path):
    p = Path(path)
    try:
        p.unlink(missing_ok=True)
    except OSError as exc:
        if exc.errno != errno.ENAMETOOLONG:
            raise
        dfd = os.open(p.parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_NOFOLLOW', 0))
        try:
            try:
                os.unlink(p.name, dir_fd=dfd)
            except FileNotFoundError:
                pass
        finally:
            os.close(dfd)


def _write_atomic_raw(path, text):
    path = Path(path)
    _assert_safe_path(path.parent)
    stage_ctx = getattr(_RESTORE_STAGE_TLS, 'root_and_stage', None)
    stage_dir = None
    if stage_ctx is not None:
        root_abs, cand_stage = stage_ctx
        if os.fspath(_canonical_path(path.parent)) == root_abs:
            private_root(cand_stage, create=True)
            stage_dir = cand_stage
    target_dir = stage_dir if stage_dir is not None else path.parent
    try:
        fd, tmp = tempfile.mkstemp(dir=target_dir)
    except OSError as exc:
        if exc.errno != errno.ENAMETOOLONG:
            raise
        fd, tmp_p = _open_stage_fd(
            target_dir,
            'tmp' + secrets.token_hex(6),
            os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0),
            0o600,
        )
        tmp = str(tmp_p)
    try:
        is_bytes = isinstance(text, (bytes, bytearray))
        open_kwargs = {'mode': 'wb'} if is_bytes else {'mode': 'w', 'encoding': 'utf-8', 'newline': ''}
        with os.fdopen(fd, **open_kwargs) as f:
            os.fchmod(fd, 0o600)
            f.write(bytes(text) if is_bytes else text)
            f.flush()
            os.fsync(fd)
        if stage_dir is not None:
            sync_dir(stage_dir)
        _replace_path(tmp, path)
        sync_dir(path.parent)
    finally:
        _unlink_path(tmp)


def atomic_write(path, text):
    _write_atomic_raw(path, text)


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
WEB_SECRETS = {
    'GOOGLE_CLIENT_SECRET': 'megaui.google_secret',
    'GITHUB_CLIENT_SECRET': 'megaui.github_secret',
    'SMTP_PASS': 'megaui.smtp_password',
    'RESEND_API_KEY': 'megaui.resend_key',
    'AI_API_KEY': 'ai.api_key',
    'FEISHU_APP_ID': 'megaui.feishu.app_id',
    'FEISHU_APP_SECRET': 'megaui.feishu.app_secret',
    'ENTERPRISE_OTP_HMAC_KEY': 'megaui.feishu.otp_hmac_key',
    'SMS_AUTH_TOKEN': 'megaui.sms.auth_token',
}
BINDINGS['megaui-next'].update(WEB_SECRETS)
SERVICE_KEYS = DB_KEYS.union(*(mapping.keys() for mapping in BINDINGS.values()))
MANAGED_ENV_SERVICES = frozenset(BINDINGS) | {'website-db-init'}
MANAGED_ENV_FILENAMES = frozenset(f'{name}.env' for name in (MANAGED_ENV_SERVICES | {'mega2-migrator'}))
GENERATION_FILE = '.generation.json'
CORE_SERVICES = ('postgres', 'rustfs', 'rustfs-init', 'mega2')
MEGAUI_SERVICES = ('megaui-next', 'megaui-collab', 'website-db-init')
RETIRED_MEGAUI_ALIASES = ('website-next',)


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


_DSN_CONFLICTING_QUERY_PARAMS = frozenset({
    'host', 'hostaddr', 'port', 'dbname', 'user', 'password',
    'passfile', 'service', 'options', 'target_session_attrs',
})


def local_dsn_matches(value, password, address=None, *, database=None, expected_ports=None):
    if not value:
        return False
    uri = urlsplit(checked(value))
    if uri.query:
        for qkey, _qval in parse_qsl(uri.query, keep_blank_values=True):
            norm_qkey = qkey.strip().lower()
            if norm_qkey in _DSN_CONFLICTING_QUERY_PARAMS or norm_qkey.startswith('options['):
                return False
    try:
        parsed_port = uri.port
        parsed_pw = unquote(uri.password or '', errors='strict')
        parsed_db = unquote(uri.path[1:], errors='strict') if uri.path.startswith('/') else ''
    except (UnicodeDecodeError, ValueError):
        return False
    allowed_hosts = {'postgres', 'localhost', '127.0.0.1', '::1'}
    addr_host = None
    addr_port = None
    addr_is_non_loopback = False
    if address:
        try:
            addr_uri = urlsplit('//' + str(address))
            addr_host = addr_uri.hostname
            addr_port = addr_uri.port
        except ValueError:
            return False
        if addr_host:
            if addr_host.lower() in ('127.0.0.1', 'localhost', '::1'):
                allowed_hosts = {'postgres', 'localhost', '127.0.0.1', '::1'}
            else:
                try:
                    addr_ip = ipaddress.ip_address(_normalize_pg_host(addr_host))
                    is_loop_ip = addr_ip.is_loopback or bool(
                        getattr(addr_ip, 'ipv4_mapped', None) is not None and addr_ip.ipv4_mapped.is_loopback
                    )
                except ValueError:
                    is_loop_ip = False
                if is_loop_ip:
                    allowed_hosts = {'postgres', 'localhost', '127.0.0.1', '::1', addr_host}
                else:
                    allowed_hosts = {addr_host}
                    addr_is_non_loopback = True
    try:
        username = unquote(uri.username or '', errors='strict')
        parsed_port = uri.port
        parsed_pw = unquote(uri.password or '', errors='strict')
        parsed_db = unquote(uri.path[1:], errors='strict') if uri.path.startswith('/') else ''
    except (UnicodeDecodeError, ValueError):
        return False
    host_ok = (uri.hostname in allowed_hosts) if addr_is_non_loopback else (_is_local_pg_host(uri.hostname) or uri.hostname in allowed_hosts)
    if not (
        uri.scheme in ('postgres', 'postgresql')
        and username == 'mega2'
        and host_ok
        and parsed_pw == password
        and (database is None or (uri.path.startswith('/') and parsed_db == database))
    ):
        return False
    effective_port = parsed_port if parsed_port is not None else 5432
    if expected_ports is not None:
        valid_ports = {int(p) for p in expected_ports if p is not None}
        if effective_port not in valid_ports:
            return False
    elif addr_port is not None:
        if uri.hostname == 'postgres':
            expected_pg_port = addr_port if addr_host == 'postgres' else 5432
            if effective_port != expected_pg_port:
                return False
        elif effective_port != addr_port:
            return False
    return True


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
        if line.endswith('\r'):
            line = line[:-1]
        if not line:
            continue
        key, sep, value = line.partition('=')
        if not sep or key in pairs or not re.fullmatch('[A-Z][A-Z_0-9]*', key):
            raise Refusal('INVALID_SERVICE_ENV')
        pairs[key] = checked(value)
    return pairs


def _read_generation(root):
    gen_path = Path(root) / GENERATION_FILE
    if not (gen_path.exists() or gen_path.is_symlink()):
        return None
    try:
        doc = json.loads(read_private(gen_path))
    except (json.JSONDecodeError, ValueError):
        return {'complete': False, 'files': []}
    if not isinstance(doc, dict):
        return {'complete': False, 'files': []}
    return doc


def _read_generation_strict(root):
    """Distinguish absent, recognized incomplete, complete, and malformed generation markers.

    Reconciliation must not treat corrupt JSON as an incomplete generation.
    """
    gen_path = Path(root) / GENERATION_FILE
    if not (gen_path.exists() or gen_path.is_symlink()):
        return 'absent', None
    try:
        doc = json.loads(read_private(gen_path))
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError, Refusal) as exc:
        raise Refusal('INVALID_PUBLISH_RECORD') from exc
    if not isinstance(doc, dict) or type(doc.get('complete')) is not bool:
        raise Refusal('INVALID_PUBLISH_RECORD')
    if doc.get('complete') is True:
        return 'complete', doc
    return 'incomplete', doc


MANAGED_EPHEMERAL_GATEWAY_KEY_FILES = (
    'rustfs-secret', 'admin-token', 'auth-secret', 'collab-token', 'mail-token',
)
MANAGED_GATEWAY_KEY_FILES = ('push-token', *MANAGED_EPHEMERAL_GATEWAY_KEY_FILES)
LEGACY_RETIRE_KEY_FILES = ('postgres-password', 'rustfs-access', *MANAGED_EPHEMERAL_GATEWAY_KEY_FILES)


def _managed_key_file_digest(root, filename):
    key_path = Path(root) / filename
    if not os.path.lexists(key_path):
        return None
    raw_bytes = read_private_bytes(key_path)
    try:
        text = raw_bytes.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise Refusal('UNSAFE_CREDENTIAL_FILE') from exc
    checked(text.removesuffix('\n'))
    return hashlib.sha256(raw_bytes).hexdigest()


def _managed_push_token_digest(root):
    return _managed_key_file_digest(root, 'push-token')


def _managed_gateway_key_digests(root):
    digests = {}
    root = Path(root)
    for fname in MANAGED_EPHEMERAL_GATEWAY_KEY_FILES:
        if os.path.lexists(root / fname):
            digest = _managed_key_file_digest(root, fname)
            if digest is not None:
                digests[fname] = digest
    return digests


_GATEWAY_NGINX_LABEL_KEYS = (
    'ai.gitmega.deploy-local.gateway',
    'ai.gitmega.bind',
    'ai.gitmega.web-port',
    'ai.gitmega.git-port',
    'ai.gitmega.object-port',
    'ai.gitmega.ssh-port',
)


def _gateway_json_has_external_nginx_labels(doc):
    nginx_spec = (doc.get('services') or {}).get('nginx')
    if not isinstance(nginx_spec, dict):
        return False
    labels = nginx_spec.get('labels')
    if isinstance(labels, dict):
        return bool(labels.get('ai.gitmega.deploy-local.gateway')) or any(
            k in labels for k in _GATEWAY_NGINX_LABEL_KEYS
        )
    if isinstance(labels, list):
        for item in labels:
            if isinstance(item, str) and '=' in item:
                k, v = item.split('=', 1)
                k = k.strip()
                if k == 'ai.gitmega.deploy-local.gateway' and v.strip():
                    return True
                if k in _GATEWAY_NGINX_LABEL_KEYS and k != 'ai.gitmega.deploy-local.gateway':
                    return True
    return False


def _compose_requires_push_token(root):
    root = Path(root)
    for name in ('deploy-local.compose.yml', 'gateway.json'):
        path = root / name
        try:
            if not (path.exists() or path.is_symlink()):
                continue
            if path.is_symlink():
                raise Refusal('UNSAFE_CREDENTIAL_FILE')
        except OSError as exc:
            if exc.errno != errno.ENAMETOOLONG:
                raise
            dfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_NOFOLLOW', 0))
            try:
                try:
                    st_entry = os.lstat(name, dir_fd=dfd)
                except FileNotFoundError:
                    continue
            finally:
                os.close(dfd)
            if stat.S_ISLNK(st_entry.st_mode):
                raise Refusal('UNSAFE_CREDENTIAL_FILE')
        text = read_regular_text(path) if name == 'deploy-local.compose.yml' else read_private(path)
        if text.lstrip().startswith('{'):
            doc = _parse_json_compose(text)
            if name == 'gateway.json' and _gateway_json_has_external_nginx_labels(doc):
                return True
            mega2_spec = (doc.get('services') or {}).get('mega2')
            if not isinstance(mega2_spec, dict):
                continue
            env_map = _extract_json_env_dict(mega2_spec.get('environment'))
            if str(env_map.get('MEGA_GIT__PUSH_AUTH') or '').strip() == 'token':
                return True
            if str(env_map.get('MEGA_PROFILE') or '').strip() == 'gateway':
                return True
            for mount in mega2_spec.get('volumes') or []:
                tgt = None
                src = None
                if isinstance(mount, dict):
                    tgt = mount.get('target')
                    src = mount.get('source')
                elif isinstance(mount, str) and ':' in mount:
                    parts = mount.split(':', 2)
                    src, tgt = parts[0], parts[1]
                if isinstance(tgt, str) and _normalize_container_path(tgt) == '/run/secrets/mega2-push-token':
                    return True
                if isinstance(src, str):
                    try:
                        decoded_src = _resolve_compose_string(src)
                    except Refusal:
                        decoded_src = src
                    if posixpath.basename(decoded_src.rstrip('/')) == 'push-token':
                        return True
        else:
            _svcs, _ef, env_vars = _parse_compose_layers(
                text, allow_base_defaults=False, include_nonsecret_env=True
            )
            for ek, ev in env_vars.get('mega2', ()):
                val = checked(ev).replace('$$', '$') if isinstance(ev, str) else ''
                if (ek == 'MEGA_GIT__PUSH_AUTH' and val == 'token') or (ek == 'MEGA_PROFILE' and val == 'gateway'):
                    return True
            for line in text.splitlines():
                clean = _strip_yaml_comment(line).strip()
                if '/run/secrets/mega2-push-token' in clean:
                    return True
    return False


def _safe_compose_requires_push_token(root):
    try:
        return _compose_requires_push_token(root)
    except Refusal:
        return True


def _assert_required_push_token(root, mode, *, gen_doc=None, ignore_files=None):
    root = Path(root)
    ignored = set(ignore_files or ())
    if 'push-token' in ignored:
        return
    if gen_doc is None and root.exists():
        gen_doc = _read_generation(root)
    expected_sha = None
    requires_pt = False
    if isinstance(gen_doc, dict):
        if gen_doc.get('managed_push_token_sha256') is not None:
            requires_pt = True
            expected_sha = gen_doc.get('managed_push_token_sha256')
        elif mode == 'storage-only' and gen_doc.get('persistent_push_token_sha256') is not None:
            requires_pt = True
            expected_sha = gen_doc.get('persistent_push_token_sha256')
    if mode == 'storage-only' and not requires_pt:
        try:
            requires_pt = _compose_requires_push_token(root)
        except Refusal as exc:
            if exc.code == 'UNSAFE_CREDENTIAL_FILE':
                raise
            requires_pt = False
    if not requires_pt:
        return
    actual_sha = _managed_push_token_digest(root)
    if actual_sha is None:
        raise Refusal('LEGACY_CREDENTIAL_MISSING')
    if expected_sha is not None:
        if (not isinstance(expected_sha, str)
                or not re.fullmatch(r'[0-9a-f]{64}', expected_sha)
                or not hmac.compare_digest(actual_sha, expected_sha)):
            raise Refusal('CREDENTIAL_CONFLICT')


def _persistent_push_token_digest_for_completion(root, files):
    root = Path(root)
    megaui_file_names = {f'{name}.env' for name in MEGAUI_SERVICES}
    if any(fname in megaui_file_names for fname in (files or ())):
        return None
    requires_pt = _compose_requires_push_token(root) or (
        os.path.lexists(root / 'gateway.json') and os.path.lexists(root / 'push-token')
    )
    if not requires_pt:
        return None
    digest = _managed_push_token_digest(root)
    if digest is None:
        raise Refusal('LEGACY_CREDENTIAL_MISSING')
    return digest


def _verified_managed_pending_push_token(root, doc=None):
    root = Path(root)
    if doc is None:
        doc = _read_generation(root) if root.exists() else None
    if not isinstance(doc, dict) or doc.get('complete') is True or doc.get('adopted'):
        return False
    if not doc.get('publication_pending') or doc.get('rollback_failed'):
        return False
    compose_path = root / 'deploy-local.compose.yml'
    if not os.path.lexists(compose_path) or compose_path.is_symlink():
        return False
    recorded = doc.get('managed_push_token_sha256')
    if not isinstance(recorded, str) or not re.fullmatch(r'[0-9a-f]{64}', recorded):
        return False
    push_path = root / 'push-token'
    if not os.path.lexists(push_path):
        return False
    try:
        actual = _managed_push_token_digest(root)
    except Refusal:
        return False
    return actual is not None and hmac.compare_digest(actual, recorded)


def _verified_managed_pending_gateway_keys(root, doc=None, *, ignore_files=None):
    root = Path(root)
    ignored = {f for f in (ignore_files or ()) if f in MANAGED_EPHEMERAL_GATEWAY_KEY_FILES}
    if doc is None:
        doc = _read_generation(root) if root.exists() else None
    if not isinstance(doc, dict) or doc.get('complete') is True or doc.get('adopted'):
        return None
    if not doc.get('publication_pending') or doc.get('rollback_failed'):
        return None
    compose_path = root / 'deploy-local.compose.yml'
    if not os.path.lexists(compose_path) or compose_path.is_symlink():
        return None
    recorded = doc.get('managed_gateway_keys_sha256')
    if recorded is None:
        if any(fname not in ignored and os.path.lexists(root / fname) for fname in MANAGED_EPHEMERAL_GATEWAY_KEY_FILES):
            return None
        return set()
    if (
        not isinstance(recorded, dict)
        or not set(recorded).issubset(MANAGED_EPHEMERAL_GATEWAY_KEY_FILES)
        or any(not isinstance(v, str) or not re.fullmatch(r'[0-9a-f]{64}', v) for v in recorded.values())
    ):
        return None
    for fname in MANAGED_EPHEMERAL_GATEWAY_KEY_FILES:
        if fname in ignored:
            continue
        fpath = root / fname
        if not os.path.lexists(fpath):
            continue
        exp_sha = recorded.get(fname)
        if exp_sha is None:
            return None
        try:
            actual_sha = _managed_key_file_digest(root, fname)
        except Refusal:
            return None
        if actual_sha is None or not hmac.compare_digest(actual_sha, exp_sha):
            return None
    return set(recorded.keys())


def _verified_pending_env_digests(root, doc):
    root = Path(root)
    if not isinstance(doc, dict) or not doc.get('publication_pending'):
        return True
    files = doc.get('files')
    recorded = doc.get('pending_env_sha256')
    if not isinstance(files, list) or not files or not isinstance(recorded, dict):
        return False
    if set(recorded) != set(files):
        return False
    for fname in files:
        exp_sha = recorded.get(fname)
        if not isinstance(exp_sha, str) or not re.fullmatch(r'[0-9a-f]{64}', exp_sha):
            return False
        fpath = root / fname
        if not os.path.lexists(fpath):
            return False
        try:
            actual_sha = hashlib.sha256(read_private_bytes(fpath)).hexdigest()
        except Refusal:
            return False
        if not hmac.compare_digest(actual_sha, exp_sha):
            return False
    return True


def _has_legacy_megaui_evidence(root, saved=None):
    root = Path(root)
    if saved and ADMIN in saved:
        return True
    if any((root / name).exists() or (root / name).is_symlink()
           for name in ('admin-token', 'auth-secret', 'collab-token', 'mail-token')):
        return True
    megaui_keys = {
        'BETTER_AUTH_SECRET', 'MEGA2_INTERNAL_ADMIN_BEARER', 'MEGA2_INTERNAL_MAIL_BEARER',
        'MEGA_COLLAB_INTERNAL_TOKEN', 'MEGA_OAUTH__INTERNAL_ADMIN_TOKEN', 'DATABASE_ADMIN_URL',
        *WEB_SECRETS.keys(),
    }
    for name in ('deploy-local.compose.yml', 'gateway.json'):
        path = root / name
        if not (path.exists() or path.is_symlink()):
            continue
        try:
            text = read_private(path)
        except Refusal:
            return True
        if text.lstrip().startswith('{'):
            try:
                doc = _parse_json_compose(text)
            except Refusal:
                return True
            services = doc.get('services') or {}
            if any(svc in services for svc in ('megaui-next', 'website-next', 'megaui-collab', 'website-db-init')):
                return True
        else:
            if re.search(r'(?m)^\s*(?:megaui-next|website-next|megaui-collab|website-db-init)\s*:\s*$', text):
                return True
        try:
            for svc, key, _val in _legacy_service_envs(text, allow_base_defaults=False):
                if svc in ('megaui-next', 'website-next', 'megaui-collab', 'website-db-init') or key in megaui_keys:
                    return True
        except Refusal:
            return True
    return False


def generation_complete(root, mode='storage-only', address=None, ignore_files=None):
    root = Path(root)
    ignored_gw = {f for f in (ignore_files or ()) if f in MANAGED_GATEWAY_KEY_FILES}
    megaui_file_names = {f'{name}.env' for name in MEGAUI_SERVICES}
    has_web_env = any((root / fname).exists() or (root / fname).is_symlink() for fname in megaui_file_names)
    doc = _read_generation(root)
    saved = None
    has_ta = mode == 'megaui' and ((root / 'test-account.json').exists() or (root / 'test-account.json').is_symlink())
    has_deploy_compose = (root / 'deploy-local.compose.yml').exists() or (root / 'deploy-local.compose.yml').is_symlink()
    if doc is not None:
        files = doc.get('files')
        if not isinstance(files, list) or not files or not all(isinstance(item, str) for item in files):
            return False
        for fname in files:
            fpath = root / fname
            if not (fpath.exists() or fpath.is_symlink()):
                return False
        if any(fname in megaui_file_names for fname in files):
            has_web_env = True
        if doc.get('complete') is True:
            if mode == 'storage-only' and 'push-token' not in ignored_gw:
                try:
                    _assert_required_push_token(root, mode, gen_doc=doc, ignore_files=ignored_gw)
                except Refusal:
                    return False
        else:
            verified_managed_push_token = _verified_managed_pending_push_token(root, doc)
            verified_managed_gw_keys = _verified_managed_pending_gateway_keys(root, doc, ignore_files=ignored_gw)
            if doc.get('publication_pending') and not _verified_pending_env_digests(root, doc):
                return False
            if doc.get('publication_pending') and verified_managed_gw_keys is None:
                return False
            exempt_legacy = set(ignored_gw)
            if verified_managed_push_token:
                exempt_legacy.add('push-token')
            if verified_managed_gw_keys:
                exempt_legacy.update(verified_managed_gw_keys)
            legacy_files = [
                fname for fname in LEGACY
                if fname not in exempt_legacy
            ]
            if (
                doc.get('adopted')
                or (doc.get('publication_pending') and not has_deploy_compose)
                or doc.get('rollback_failed')
                or (doc.get('managed_push_token_sha256') is not None and not verified_managed_push_token and 'push-token' not in ignored_gw)
                or (
                    mode == 'storage-only'
                    and 'push-token' not in ignored_gw
                    and _safe_compose_requires_push_token(root)
                    and not verified_managed_push_token
                )
                or (doc.get('managed_gateway_keys_sha256') is not None and verified_managed_gw_keys is None)
                or _inline_legacy_secrets(root)
                or any((root / fname).exists() or (root / fname).is_symlink() for fname in legacy_files)
                or (has_ta and not has_deploy_compose)
            ):
                return False
            saved = saved_values(root, validate_dsns=False)
            if set(required('storage-only')) - saved.keys():
                return False
    else:
        if (
            (mode == 'storage-only' and 'push-token' not in ignored_gw and _safe_compose_requires_push_token(root))
            or _inline_legacy_secrets(root)
            or any((root / fname).exists() or (root / fname).is_symlink() for fname in LEGACY)
            or (has_ta and not has_deploy_compose)
        ):
            return False
    expected = set(CORE_SERVICES)
    if saved is None:
        saved = saved_values(root, validate_dsns=False)
    if mode == 'megaui' and not has_web_env and (doc is None or doc.get('complete') is not True):
        if _has_legacy_megaui_evidence(root, saved=saved):
            has_web_env = True
    if mode == 'megaui' and has_web_env:
        expected.update(MEGAUI_SERVICES)
    eff_key_mode = 'megaui' if (mode == 'megaui' and has_web_env) else 'storage-only'
    req_env = service_env(eff_key_mode, {k: 'probe' for k in required(eff_key_mode)})
    for name in expected:
        path = root / f'{name}.env'
        if not (path.exists() or path.is_symlink()):
            return False
        pairs = read_env(path)
        if set(req_env[name]) - pairs.keys():
            return False
    if set(required('storage-only')) - saved.keys():
        return False
    if mode == 'megaui' and has_web_env and (set(required('megaui')) - saved.keys()):
        return False
    has_complete_marker = bool(doc is not None and doc.get('complete') is True)
    adopted_marker = bool(doc is not None and doc.get('adopted'))
    if _compose_overlay_noncanonical(
        root,
        expected,
        allow_matching_adopted_inline=bool(has_complete_marker and adopted_marker),
        saved=saved,
        has_complete_marker=has_complete_marker,
        check_gateway=True,
        require_all_expected=True,
        address=address,
    ):
        return False
    return True


def external_generation_complete(root, mode='storage-only', *, allow_leftover_postgres_env=False,
                                 expected_external=None, expected_role=None):
    root = Path(root)
    if not allow_leftover_postgres_env and os.path.lexists(root / 'postgres.env'):
        return False
    if not _has_saved_business_dsn(root):
        return False
    doc = _read_generation(root)
    has_ext_target = _find_external_env_target(
        root, expected_external=expected_external, expected_role=expected_role
    ) is not None
    if expected_external is not None and not has_ext_target:
        return False
    if not has_ext_target:
        if not (isinstance(doc, dict) and doc.get('complete') is True
                and isinstance(doc.get('files'), list)
                and 'postgres.env' not in doc['files']):
            return False
    megaui_file_names = {f'{name}.env' for name in MEGAUI_SERVICES}
    has_web_env = any(os.path.lexists(root / fname) for fname in megaui_file_names)
    if doc is not None:
        if doc.get('complete') is not True:
            return False
        files = doc.get('files')
        if not isinstance(files, list) or not files or not all(isinstance(item, str) for item in files):
            return False
        for fname in files:
            if fname == 'postgres.env':
                continue
            fpath = root / fname
            if not (fpath.exists() or fpath.is_symlink()):
                return False
        if any(fname in megaui_file_names for fname in files):
            has_web_env = True
    expected = {'rustfs', 'rustfs-init', 'mega2'}
    if mode == 'megaui' and has_web_env:
        expected.update({'megaui-next', 'megaui-collab'})
    for name in expected:
        path = root / f'{name}.env'
        if not (path.exists() or path.is_symlink()):
            return False
    saved = saved_values(root, validate_dsns=False)
    if set(required('storage-only', local=False)) - saved.keys():
        return False
    if mode == 'megaui' and has_web_env and (set(required('megaui', local=False)) - saved.keys()):
        return False
    target_pws = []
    for service in ('mega2', 'megaui-next', 'megaui-collab', 'website-db-init', 'mega2-migrator'):
        path = root / (service + '.env')
        if not (path.exists() or path.is_symlink()):
            continue
        for key, value in read_env(path).items():
            if key not in DB_KEYS:
                continue
            role, endpoint, pw = _dsn_target_identity(value)
            matched = False
            for prev_role, prev_ep, prev_pw in target_pws:
                if prev_role == role and _endpoint_matches(endpoint, prev_ep):
                    if prev_pw != pw:
                        return False
                    matched = True
                    break
            if not matched:
                target_pws.append((role, endpoint, pw))
    return True


def _completed_generation_for_target(root, values, mode=None):
    root = Path(root)
    if not root.is_dir():
        return False
    mode_name = mode or values.get('deployment.mode', 'storage-only')
    supplied_biz = [(k, values[k]) for k in EXTERNAL_BIZ_KEYS if values.get(k)]
    ext_admin = values.get('database.external_admin_url')
    has_ext_supply = bool(supplied_biz) or bool(ext_admin)
    if has_ext_supply or values.get('database.mode') == 'external':
        exp_ext = None
        exp_role = None
        if supplied_biz:
            try:
                identities = [_dsn_target_identity(dsn) for _k, dsn in supplied_biz]
            except Refusal:
                return False
            exp_role, exp_ext, _pw = identities[0]
            if any(r != exp_role or not _endpoint_matches(ep, exp_ext) for r, ep, _pw in identities[1:]):
                return False
            if len({pw for _r, _ep, pw in identities if pw}) > 1:
                return False
        elif ext_admin:
            try:
                _adm_role, exp_ext, _adm_pw = _dsn_target_identity(ext_admin)
            except Refusal:
                return False
        return external_generation_complete(
            root,
            mode_name,
            allow_leftover_postgres_env=bool(has_ext_supply),
            expected_external=exp_ext,
            expected_role=exp_role,
        )
    if os.path.lexists(root / 'postgres.env'):
        if not generation_complete(root, mode_name):
            return False
        saved = saved_values(root)
        _validate_saved_dsns(root, saved, password=saved.get(PG))
        return True
    return external_generation_complete(root, mode_name)


def _restore_file(path, content, mode=0o600):
    """Best-effort atomic restore used during rollback without failing on sync_dir."""
    path = Path(path)
    _assert_safe_path(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    is_bytes = isinstance(content, (bytes, bytearray))
    try:
        open_kwargs = {'mode': 'wb'} if is_bytes else {'mode': 'w', 'encoding': 'utf-8', 'newline': ''}
        with os.fdopen(fd, **open_kwargs) as f:
            os.fchmod(fd, mode)
            f.write(bytes(content) if isinstance(content, bytearray) else content)
            f.flush()
            os.fsync(fd)
        os.replace(tmp, path)
        try:
            sync_dir(path.parent)
        except BaseException:
            pass
    finally:
        try:
            Path(tmp).unlink(missing_ok=True)
        except OSError:
            pass


def publish(root, env, *, retire=(), adopted=None, mark_complete=True, prebuilt=None, database_mode=None,
            pending_publication=False, pending_compose_services=None, pending_otp_key_sha256=None):
    payloads = {}
    for name, data in env.items():
        if not re.fullmatch('[a-z0-9-]+', name):
            raise Refusal('INVALID_SERVICE')
        text = ''.join(f'{key}={checked(value)}\n' for key, value in sorted(data.items()))
        if len(text.encode('utf-8')) > MAX_CREDENTIAL_FILE_BYTES:
            raise Refusal('UNSAFE_CREDENTIAL_FILE')
        payloads[name] = text
    retire_names = []
    for name in sorted(set(retire) - set(payloads)):
        if not re.fullmatch('[a-z0-9-]+', name):
            raise Refusal('INVALID_SERVICE')
        retire_names.append(name)
    root = Path(root)
    root_existed = os.path.lexists(root)
    private_root(root, create=True)
    gen_path = root / GENERATION_FILE
    prev_gen = read_private_bytes(gen_path) if os.path.lexists(gen_path) else None
    prev_files = []
    prev_adopted = False
    prev_prebuilt = False
    prev_db_mode = None
    if prev_gen is not None:
        try:
            prev_doc = json.loads(prev_gen.decode('utf-8'))
            if isinstance(prev_doc, dict):
                if isinstance(prev_doc.get('files'), list):
                    prev_files = [item for item in prev_doc['files'] if isinstance(item, str)]
                prev_adopted = bool(prev_doc.get('adopted'))
                prev_prebuilt = bool(prev_doc.get('prebuilt'))
                if isinstance(prev_doc.get('database_mode'), str) and prev_doc['database_mode']:
                    prev_db_mode = prev_doc['database_mode']
        except (UnicodeDecodeError, json.JSONDecodeError):
            prev_files = []
    is_adopted = prev_adopted if adopted is None else bool(adopted)
    is_prebuilt = prev_prebuilt if prebuilt is None else bool(prebuilt)
    eff_db_mode = prev_db_mode if database_mode is None else database_mode
    pending_push_token_sha256 = (
        _managed_push_token_digest(root)
        if (pending_publication and not is_adopted and not mark_complete)
        else None
    )
    pending_gateway_keys_sha256 = (
        _managed_gateway_key_digests(root)
        if (pending_publication and not is_adopted and not mark_complete)
        else {}
    )
    new_files = [f'{name}.env' for name in payloads]
    retired_file_names = {f'{name}.env' for name in retire_names}
    if set(CORE_SERVICES).issubset(payloads):
        final_files = sorted(new_files)
    else:
        existing_envs = [p.name for p in root.glob('*.env') if p.is_file() and p.name in MANAGED_ENV_FILENAMES]
        final_files = sorted((set(prev_files) | set(existing_envs) | set(new_files)) - retired_file_names)
    pending_env_sha256 = {}
    if pending_publication and not mark_complete:
        for fname in final_files:
            svc_name = fname[:-4] if fname.endswith('.env') else None
            if svc_name in payloads:
                raw_env_bytes = payloads[svc_name].encode('utf-8')
            else:
                raw_env_bytes = read_private_bytes(root / fname)
            pending_env_sha256[fname] = hashlib.sha256(raw_env_bytes).hexdigest()
    backups = {}
    staged = {}
    retire_targets = []
    live_stage_dir = root / PUBLISH_LIVE_STAGE_DIR
    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_term = signal.getsignal(signal.SIGTERM) if is_main_thread else None

    def _on_term(_signum, _frame):
        raise SystemExit(143)

    if is_main_thread:
        signal.signal(signal.SIGTERM, _on_term)
    try:
        _cleanup_publish_live_stage(root)
        private_root(live_stage_dir, create=True)
        for name, text in payloads.items():
            target = root / (name + '.env')
            _assert_safe_path(target)
            backups[target] = read_private_bytes(target) if os.path.lexists(target) else None
            fd, tmp_path = _open_stage_fd(
                live_stage_dir,
                name + '.env',
                os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW,
                0o600,
            )
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                os.fchmod(fd, 0o600)
                f.write(text)
                f.flush()
                os.fsync(fd)
            staged[target] = tmp_path
        sync_dir(live_stage_dir)
        for name in retire_names:
            target = root / (name + '.env')
            _assert_safe_path(target)
            if os.path.lexists(target):
                backups[target] = read_private_bytes(target)
                retire_targets.append(target)
        if (not mark_complete) or len(payloads) > 1 or prev_gen is not None or retire_targets:
            pre_doc = {'version': 1, 'complete': False, 'files': final_files}
            if is_adopted:
                pre_doc['adopted'] = True
            if pending_publication:
                pre_doc['publication_pending'] = True
                pre_doc['pending_env_sha256'] = pending_env_sha256
                if pending_compose_services is not None:
                    pre_doc['pending_compose_services'] = sorted(pending_compose_services)
                if pending_push_token_sha256 is not None:
                    pre_doc['managed_push_token_sha256'] = pending_push_token_sha256
                if pending_gateway_keys_sha256:
                    pre_doc['managed_gateway_keys_sha256'] = pending_gateway_keys_sha256
                if pending_otp_key_sha256 is not None:
                    pre_doc['managed_otp_key_sha256'] = pending_otp_key_sha256
            if eff_db_mode:
                pre_doc['database_mode'] = eff_db_mode
            if is_prebuilt:
                pre_doc['prebuilt'] = True
            atomic_write(gen_path, json.dumps(pre_doc) + '\n')
        for target, tmp_path in staged.items():
            _replace_path(tmp_path, target)
        for target in retire_targets:
            target.unlink(missing_ok=True)
        _cleanup_publish_live_stage(root)
        sync_dir(root)
        if mark_complete:
            done_doc = {'version': 1, 'complete': True, 'files': final_files}
            if is_adopted:
                done_doc['adopted'] = True
            persistent_pt_sha = _persistent_push_token_digest_for_completion(root, final_files)
            if persistent_pt_sha is not None:
                done_doc['persistent_push_token_sha256'] = persistent_pt_sha
            if eff_db_mode:
                done_doc['database_mode'] = eff_db_mode
            if is_prebuilt:
                done_doc['prebuilt'] = True
            atomic_write(gen_path, json.dumps(done_doc) + '\n')
    except BaseException as exc:
        rollback_failures = []
        for tmp_path in staged.values():
            try:
                _unlink_path(tmp_path)
            except BaseException as cln_exc:
                rollback_failures.append((tmp_path.name, cln_exc))
        try:
            _cleanup_publish_live_stage(root)
        except BaseException:
            pass
        for target, prev in backups.items():
            try:
                if prev is None:
                    target.unlink(missing_ok=True)
                else:
                    atomic_write(target, prev)
            except BaseException as rb_exc:
                rollback_failures.append((target.name, rb_exc))
        if not rollback_failures:
            try:
                sync_dir(root)
                if mark_complete or not os.path.lexists(root / PUBLISH_TX):
                    if prev_gen is None:
                        gen_path.unlink(missing_ok=True)
                    else:
                        atomic_write(gen_path, prev_gen)
                    sync_dir(root)
            except BaseException as gen_exc:
                rollback_failures.append((GENERATION_FILE, gen_exc))
        if not rollback_failures and not root_existed:
            try:
                root.rmdir()
            except BaseException:
                pass
        if rollback_failures:
            incomplete_files = sorted(set(prev_files) | set(final_files) | {t.name for t in backups})
            try:
                fail_doc = {'version': 1, 'complete': False, 'files': incomplete_files, 'rollback_failed': True}
                if is_adopted:
                    fail_doc['adopted'] = True
                atomic_write(gen_path, json.dumps(fail_doc) + '\n')
            except BaseException:
                pass
            failed_names = ', '.join(name for name, _ in rollback_failures)
            print(f'credential rollback failed for: {failed_names}', file=sys.stderr)
            raise Refusal('ROLLBACK_FAILED') from exc
        raise
    finally:
        if is_main_thread:
            signal.signal(signal.SIGTERM, prev_term)


def _mark_generation_complete(root):
    root = Path(root)
    gen_path = root / GENERATION_FILE
    doc = _read_generation(root)
    if not isinstance(doc, dict) or not isinstance(doc.get('files'), list):
        raise Refusal('UNMANAGED_VOLUME')
    done_doc = dict(doc)
    done_doc.pop('publication_pending', None)
    done_doc.pop('pending_compose_services', None)
    done_doc.pop('pending_env_sha256', None)
    done_doc.pop('managed_push_token_sha256', None)
    done_doc.pop('managed_gateway_keys_sha256', None)
    done_doc.pop('managed_otp_key_sha256', None)
    persistent_pt_sha = _persistent_push_token_digest_for_completion(root, done_doc['files'])
    if persistent_pt_sha is not None:
        done_doc['persistent_push_token_sha256'] = persistent_pt_sha
    else:
        done_doc.pop('persistent_push_token_sha256', None)
    done_doc['complete'] = True
    atomic_write(gen_path, json.dumps(done_doc) + '\n')
    sync_dir(root)


def saved_values(root, *, validate_dsns=True):
    values = {}
    for name, mapping in BINDINGS.items():
        path = root / (name + '.env')
        if path.exists() or path.is_symlink():
            for key, value in read_env(path).items():
                if key in mapping and values.setdefault(mapping[key], value) != value:
                    raise Refusal('CREDENTIAL_CONFLICT')
    if validate_dsns:
        _validate_saved_dsns(root, values)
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
    ('mega2-snowflake-cutover', 'MEGA_DATABASE__DB_URL'): 'mega2',
    ('mega2-snowflake-cutover', 'MEGA_DATABASE__VIEWS_URL'): 'mega2',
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


def _assert_saved_db_dsns(root, saved, address=None, expected_ports=None):
    if PG not in saved:
        return
    _validate_saved_dsns(root, saved, password=saved[PG], address=address, expected_ports=expected_ports)


def _assert_complete_recorded_megaui(root, mode, saved):
    if mode != 'megaui' or not _is_recorded_megaui_deployment(root, saved):
        return
    if set(required('megaui')) - saved.keys():
        raise Refusal('UNMANAGED_VOLUME')
    _assert_complete_service_envs(root, 'megaui')


def _is_fresh_empty_bind(path, info):
    """Return True only when DL_FRESH_EMPTY_BINDS pins this exact (realpath, dev, ino)."""
    rec_path = os.environ.get('DL_FRESH_EMPTY_BINDS')
    if not rec_path:
        return False
    rec = Path(rec_path)
    try:
        rec_info = rec.lstat()
        if not stat.S_ISREG(rec_info.st_mode) or stat.S_ISLNK(rec_info.st_mode):
            return False
        if rec_info.st_uid != os.getuid():
            return False
        raw = read_private_bytes(rec)
        entries = json.loads(raw.decode('utf-8'))
    except (OSError, Refusal, UnicodeDecodeError, ValueError):
        return False
    if not isinstance(entries, list):
        return False
    canon = os.path.realpath(path)
    for item in entries:
        if not isinstance(item, dict):
            continue
        if (
            item.get('path') == canon
            and type(item.get('dev')) is int
            and type(item.get('ino')) is int
            and item['dev'] == info.st_dev
            and item['ino'] == info.st_ino
        ):
            return True
    return False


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
    except PermissionError:
        return not _is_fresh_empty_bind(path, info)
    except OSError:
        return True


def _surviving_dsns(root):
    found = []
    root = Path(root)
    for name in ('mega2', 'megaui-next', 'megaui-collab', 'website-db-init'):
        path = root / (name + '.env')
        if not (path.exists() or path.is_symlink()):
            continue
        for key, value in read_env(path).items():
            if key in DB_KEYS:
                found.append(value)
    return found


def _validate_saved_dsns(root, saved, password=None, address=None, expected_ports=None):
    candidate = password if password is not None else saved.get(PG)
    extracted = []
    loopback_ports = set()
    root = Path(root)
    has_pg_env = os.path.lexists(root / 'postgres.env')
    external_targets = []
    has_local_host = False
    published_ports = _compose_pg_expected_ports(root / 'deploy-local.compose.yml') if expected_ports is None else None
    for name in ('mega2', 'megaui-next', 'megaui-collab', 'website-db-init'):
        path = root / (name + '.env')
        if not (path.exists() or path.is_symlink()):
            continue
        for key, value in read_env(path).items():
            if key not in DB_KEYS:
                continue
            expected_db = EXPECTED_DB_BY_SERVICE_KEY.get((name, key))
            if expected_db is None:
                raise Refusal('CREDENTIAL_CONFLICT')
            uri = urlsplit(checked(value))
            extracted.append(unquote(uri.password or '', errors='strict'))
            if candidate is not None or has_pg_env or _is_local_pg_host(uri.hostname):
                if candidate is None:
                    has_local_host = True
                if (uri.hostname or '').lower() in ('127.0.0.1', 'localhost', '::1'):
                    loopback_ports.add(uri.port if uri.port is not None else 5432)
                pw_to_check = candidate if candidate is not None else extracted[-1]
                if expected_ports is not None:
                    matched = local_dsn_matches(value, pw_to_check, address=address, database=expected_db, expected_ports=expected_ports)
                elif published_ports:
                    ports_for_uri = {5432} if uri.hostname == 'postgres' else published_ports
                    addr_host = urlsplit('//' + str(address)).hostname if address else None
                    pass_addr = address if (addr_host and (addr_host.lower() == 'postgres' or not _is_local_pg_host(addr_host))) else None
                    matched = local_dsn_matches(value, pw_to_check, address=pass_addr, database=expected_db, expected_ports=ports_for_uri)
                else:
                    matched = local_dsn_matches(value, pw_to_check, address=address, database=expected_db)
                if not matched:
                    raise Refusal('CREDENTIAL_CONFLICT')
            else:
                if uri.scheme not in ('postgres', 'postgresql') or not uri.hostname or not uri.username:
                    raise Refusal('CREDENTIAL_CONFLICT')
                external_targets.append((unquote(uri.username or ''), f'{uri.hostname}:{_dsn_port(uri)}'))
    if len(loopback_ports) > 1:
        raise Refusal('CREDENTIAL_CONFLICT')
    if candidate is None and has_local_host and external_targets:
        raise Refusal('CREDENTIAL_CONFLICT')
    if len(set(external_targets)) > 1:
        raise Refusal('CREDENTIAL_CONFLICT')
    if extracted and len(set(extracted)) != 1:
        raise Refusal('CREDENTIAL_CONFLICT')
    if candidate is not None and extracted and extracted[0] != candidate:
        raise Refusal('CREDENTIAL_CONFLICT')


def _is_disposable_incomplete_generation(root, *, existing=False, has_retained_bind=False, gen_doc=None,
                                         raise_on_probe_error=True):
    root = Path(root)
    if not root.exists() or existing or has_retained_bind:
        return False
    if gen_doc is None:
        gen_doc = _read_generation(root)
    if gen_doc is None or gen_doc.get('complete') is True or gen_doc.get('adopted'):
        return False
    if (_project_has_containers(root.name, raise_on_error=raise_on_probe_error)
            or _has_legacy_evidence(root, existing=False, raise_on_probe_error=raise_on_probe_error)):
        return False
    return True


def ensure_project_secrets(root, mode='storage-only', explicit_secrets=None, *, existing=False,
                           pgdata=None, dry_run=False, address=None, wipe=False, rustfs=None,
                           adopted=False, ignore_files=None):
    render_address = 'postgres:5432' if address is None else address
    root = Path(root)
    _validate_live_files(root)
    needed = required(mode)
    has_retained_bind = retained(pgdata) or retained(rustfs)
    if wipe and (has_retained_bind or existing):
        raise Refusal('UNMANAGED_VOLUME')
    volume_bound = required('storage-only')
    gen_doc = _read_generation(root)
    disposable_incomplete = (
        not wipe and not adopted
        and _is_disposable_incomplete_generation(
            root, existing=existing, has_retained_bind=has_retained_bind, gen_doc=gen_doc
        )
    )
    saved = {} if disposable_incomplete else saved_values(root, validate_dsns=False)
    if not disposable_incomplete and (existing or has_retained_bind or (not wipe and (saved or any(root.glob('*.env')) or gen_doc is not None))):
        if not adopted:
            if not generation_complete(root, mode, address=address, ignore_files=ignore_files):
                raise Refusal('UNMANAGED_VOLUME')
            if set(volume_bound) - saved.keys():
                raise Refusal('UNMANAGED_VOLUME')
            _assert_complete_service_envs(root, 'storage-only')
    if not wipe and not disposable_incomplete and not adopted:
        _assert_complete_recorded_megaui(root, mode, saved)
    candidate_password = saved.get(PG)
    if candidate_password is None and explicit_secrets:
        candidate_password = explicit_secrets.get(PG)
    validate_address = address
    if (
        not adopted and not wipe
        and not (gen_doc and gen_doc.get('adopted'))
        and generation_complete(root, mode, ignore_files=ignore_files)
        and _compose_pg_expected_ports(root / 'deploy-local.compose.yml') is None
        and saved
    ):
        addr_host = urlsplit('//' + str(address)).hostname if address else None
        if address is None or addr_host in ('127.0.0.1', 'localhost', '::1'):
            saved_dsns = _surviving_dsns(root)
            if saved_dsns and all((urlsplit(d).hostname or '').lower() in ('127.0.0.1', 'localhost', '::1') for d in saved_dsns):
                validate_address = None
    _validate_saved_dsns(root, saved, password=candidate_password, address=validate_address)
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
    env = service_env(mode, values, render_address)
    if not dry_run:
        retire = ((MANAGED_ENV_SERVICES | set(RETIRED_MEGAUI_ALIASES)) - set(env)) if (wipe or disposable_incomplete) else ()
        publish_adopted = False if (wipe or disposable_incomplete) else (True if adopted else None)
        publish(root, env, retire=retire, adopted=publish_adopted)
    return env


# Installer entry points.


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
    try:
        result = subprocess.run(argv, input=payload, text=True, capture_output=True,
                                env=env, timeout=15, check=False)
    except FileNotFoundError as exc:
        if head == 'psql':
            raise Refusal(
                'PSQL_NOT_FOUND',
                'psql client binary not found on PATH; install psql on the installer host.',
            ) from exc
        raise Refusal('PROBE_FAILED') from exc
    except subprocess.TimeoutExpired as exc:
        raise Refusal('PROBE_FAILED') from exc
    if result.returncode:
        stderr = (result.stderr or '').lower()
        if (
            any(tok in stderr for tok in (
                'password authentication failed',
                'authentication failed for user',
                'scram authentication failed',
                'no password supplied',
                'passwort-authentifizierung',
                'authentification par mot de passe',
                'autenticación password falló',
                'falha na autenticação',
                'autenticazione con password fallita',
                '密码认证失败',
                '口令认证失败',
                'パスワード認証に失敗',
            ))
            or re.search(r'\b28p01\b', stderr)
            or re.search(r'(?:sqlstate|code|error|fatal)[:=\s\[]+28(?:p01|000)\b', stderr)
        ):
            raise Refusal('AUTH_REJECTED')
        raise Refusal('PROBE_FAILED')
    return result.stdout


PROJECT_VOLUMES = ('mega2-postgres', 'mega2-redis', 'mega2-rustfs', 'mega2-data')
OFFICIAL_TEMPLATES = (
    'linux-storage-only-compose.yml',
    'linux-megaui-compose.yml',
    'macos-orbstack-storage-only-compose.yml',
    'macos-orbstack-megaui-compose.yml',
)
PG_AUTH_SQL = (
    "BEGIN READ ONLY; "
    "SELECT 'ok', COALESCE(host(inet_client_addr()), ''), "
    "COALESCE((SELECT json_agg(r ORDER BY r.rule_number)::text "
    "FROM pg_hba_file_rules r WHERE r.error IS NULL), '[]'), "
    "COALESCE(SYSTEM_USER, ''); "
    "ROLLBACK;"
)


_INSTALLER_PRIVATE_VOLUMES = {
    'mega2-config': (re.compile(r'^mega2-config-[0-9a-f]{32}$'), '/etc/mega2'),
    'mega2-secrets': (re.compile(r'^mega2-secrets-[0-9a-f]{32}$'), '/run/secrets'),
}
_INSTALLER_PRIVATE_VOLUME_SERVICES = frozenset({'mega2', 'mega2-data-migrate', 'mega2-snowflake-cutover'})


def _is_installer_private_volume(model, vol_key, vol_spec):
    """Return True only for strict KRD-53 installer-managed external private volumes."""
    if not isinstance(model, dict) or vol_key not in _INSTALLER_PRIVATE_VOLUMES:
        return False
    if not isinstance(vol_spec, dict) or vol_spec.get('external') is not True:
        return False
    if not (set(vol_spec.keys()) <= {'external', 'name'}):
        return False
    name_re, expected_target = _INSTALLER_PRIVATE_VOLUMES[vol_key]
    vol_name = vol_spec.get('name')
    if not isinstance(vol_name, str) or not name_re.fullmatch(vol_name):
        return False
    services = model.get('services')
    if not isinstance(services, dict):
        return False
    matched_refs = 0
    for svc_name, svc_spec in services.items():
        if not isinstance(svc_spec, dict):
            continue
        for mount in svc_spec.get('volumes') or []:
            if isinstance(mount, str):
                if ':' in mount and mount.split(':', 1)[0].strip() == vol_key:
                    return False
                continue
            if not isinstance(mount, dict):
                continue
            if mount.get('source') != vol_key:
                continue
            if mount.get('type') != 'volume':
                return False
            if svc_name not in _INSTALLER_PRIVATE_VOLUME_SERVICES:
                return False
            raw_target = mount.get('target')
            if not isinstance(raw_target, str) or not raw_target.startswith('/'):
                return False
            if posixpath.normpath(raw_target) != expected_target:
                return False
            if mount.get('read_only') is not True:
                return False
            vol_opts = mount.get('volume')
            if not isinstance(vol_opts, dict) or vol_opts.get('nocopy') is not True or 'subpath' in vol_opts:
                return False
            matched_refs += 1
    return matched_refs > 0


def model_volume_names(model, project):
    if not isinstance(model, dict):
        return set()
    names = set()
    top_volumes = model.get('volumes') or {}
    if not isinstance(top_volumes, dict):
        top_volumes = {}
    for vol_key, vol_spec in top_volumes.items():
        if _is_installer_private_volume(model, vol_key, vol_spec):
            continue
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


def inspect_volumes(project, volume_names=None, model=None, exact_names=None, excluded_names=None):
    names = {line.strip() for line in quiet(['docker', 'volume', 'ls', '--format', '{{.Name}}']).splitlines() if line.strip()}
    labels = quiet(['docker', 'volume', 'ls', '-q', '--filter', 'label=com.docker.compose.project=' + project])
    labeled_names = {line.strip() for line in labels.splitlines() if line.strip()}
    expected = {f'{project}_{vol}' for vol in (volume_names or PROJECT_VOLUMES)} | model_volume_names(model, project)
    if exact_names:
        expected.update(exact_names)
    if excluded_names:
        excluded = set(excluded_names)
        expected -= excluded
        labeled_names -= excluded
    return bool(labeled_names) or bool(names & expected)


def _volume_driver_retained(cfg):
    if cfg is None:
        return False
    if not isinstance(cfg, dict):
        return True
    if cfg.get('external'):
        return True
    driver = cfg.get('driver')
    if driver not in (None, '', 'local'):
        return True
    driver_opts = cfg.get('driver_opts')
    if not driver_opts:
        return False
    if not isinstance(driver_opts, dict):
        return True
    opts = {str(k): v for k, v in driver_opts.items()}
    o_vals = {p.strip().lower() for p in str(opts.get('o') or '').split(',') if p.strip()}
    dev = opts.get('device')
    is_local_bind = (
        str(opts.get('type') or '').lower() == 'none'
        and 'bind' in o_vals
        and set(opts) <= {'type', 'o', 'device'}
        and isinstance(dev, str)
        and bool(dev)
    )
    if not is_local_bind:
        return True
    dev_path = Path(dev)
    try:
        if retained(dev) or not dev_path.is_dir():
            return True
    except Refusal:
        return True
    return False


def _service_volume_sources(service):
    sources = set()
    if not isinstance(service, dict):
        return sources
    for mount in service.get('volumes') or []:
        if isinstance(mount, dict) and mount.get('type') == 'volume' and mount.get('source'):
            sources.add(str(mount['source']))
        elif isinstance(mount, str) and ':' in mount:
            cand = mount.split(':', 1)[0]
            if cand and '/' not in cand and not cand.startswith('.'):
                sources.add(cand)
    return sources


def _resolve_volume_names(project, vol_key, top_volumes, *, include_unprefixed=False):
    vol_cfg = top_volumes.get(vol_key) if isinstance(top_volumes, dict) else None
    cfg = vol_cfg if isinstance(vol_cfg, dict) else {}
    if cfg.get('name'):
        return {str(cfg['name'])}
    if cfg.get('external'):
        return {str(vol_key)}
    if isinstance(top_volumes, dict) and vol_key in top_volumes:
        return {str(vol_key), f'{project}_{vol_key}'} if include_unprefixed else {f'{project}_{vol_key}'}
    return {str(vol_key), f'{project}_{vol_key}'}


def _validate_external_volume_ownership(project, model, excluded_services=('postgres',)):
    if not isinstance(model, dict):
        return
    services = model.get('services') or {}
    top_volumes = model.get('volumes') or {}
    if not isinstance(services, dict) or not isinstance(top_volumes, dict):
        return
    excluded_set = set(excluded_services)
    removed_refs = set()
    surviving_refs = set()
    for svc_name, svc in services.items():
        refs = _service_volume_sources(svc)
        if svc_name in excluded_set:
            removed_refs.update(refs)
        else:
            surviving_refs.update(refs)
    if removed_refs & surviving_refs:
        raise Refusal(
            'AMBIGUOUS_VOLUME_OWNERSHIP',
            'Removed and surviving services share the same volume reference.',
        )
    removed_physical = set()
    for src in removed_refs:
        removed_physical.update(_resolve_volume_names(project, src, top_volumes))
    surviving_physical = set()
    for src in surviving_refs:
        surviving_physical.update(_resolve_volume_names(project, src, top_volumes))
    if removed_physical & surviving_physical:
        raise Refusal(
            'AMBIGUOUS_VOLUME_OWNERSHIP',
            'Removed and surviving services resolve to the same physical volume name.',
        )
    seen_physical = {}
    for vol_key in top_volumes:
        for phys in _resolve_volume_names(project, vol_key, top_volumes):
            prev = seen_physical.get(phys)
            if prev is not None and prev != vol_key:
                raise Refusal(
                    'AMBIGUOUS_VOLUME_OWNERSHIP',
                    f'Top-level volumes {prev!r} and {vol_key!r} collide on physical volume {phys!r}.',
                )
            seen_physical[phys] = vol_key


def _excluded_external_services(values):
    vals = values or {}
    if vals.get('database.mode') != 'external' and not vals.get('database.external_mega2_url'):
        return frozenset()
    excluded = {'postgres'}
    if vals.get('database.external_prebuilt'):
        excluded.add('website-db-init')
    if vals.get('deployment.mode') == 'storage-only':
        excluded.update((*MEGAUI_SERVICES, *RETIRED_MEGAUI_ALIASES))
    return frozenset(excluded)


def _model_volume_identities_with_excluded(project, model, *, exclude_postgres=False, excluded_services=None):
    expected_exact = set()
    has_external_or_unknown = False
    excluded_pg_names = set()
    top_volumes = model.get('volumes') or {}
    if not isinstance(top_volumes, dict):
        return expected_exact, True, excluded_pg_names
    excluded_set = (
        frozenset(excluded_services)
        if excluded_services is not None
        else (frozenset({'postgres'}) if exclude_postgres else frozenset())
    )
    if not exclude_postgres and not excluded_set:
        for vol_key, vol_cfg in top_volumes.items():
            if _is_installer_private_volume(model, vol_key, vol_cfg):
                continue
            if _volume_driver_retained(vol_cfg):
                has_external_or_unknown = True
            cfg = vol_cfg if isinstance(vol_cfg, dict) else {}
            if cfg.get('name'):
                expected_exact.add(str(cfg['name']))
            elif cfg.get('external'):
                expected_exact.add(str(vol_key))
            else:
                expected_exact.add(f'{project}_{vol_key}')
        for service in (model.get('services') or {}).values():
            if not isinstance(service, dict):
                continue
            for mount in service.get('volumes') or []:
                if not isinstance(mount, dict):
                    has_external_or_unknown = True
                    continue
                mtype = mount.get('type')
                if mtype == 'tmpfs':
                    continue
                if mtype == 'bind':
                    if not mount.get('source'):
                        has_external_or_unknown = True
                    continue
                if mtype != 'volume':
                    has_external_or_unknown = True
                    continue
                src = mount.get('source')
                if not src:
                    has_external_or_unknown = True
                    continue
                vol_cfg = top_volumes.get(src)
                if _is_installer_private_volume(model, str(src), vol_cfg):
                    continue
                if _volume_driver_retained(vol_cfg):
                    has_external_or_unknown = True
                cfg = vol_cfg if isinstance(vol_cfg, dict) else {}
                if cfg.get('name'):
                    expected_exact.add(str(cfg['name']))
                elif cfg.get('external'):
                    expected_exact.add(str(src))
                elif src in top_volumes:
                    expected_exact.add(f'{project}_{src}')
                else:
                    expected_exact.add(str(src))
                    expected_exact.add(f'{project}_{src}')
        return expected_exact, has_external_or_unknown, excluded_pg_names

    # External mode: resolve active (non-excluded) service mounts to physical volume
    # identities FIRST so an active alias can never be hidden by excluded services.
    if not excluded_set:
        excluded_set = frozenset({'postgres'})
    active_logical = set()
    active_physical = set()
    excluded_sources = set()
    for svc_name, service in (model.get('services') or {}).items():
        if svc_name in excluded_set:
            excluded_sources.update(_service_volume_sources(service))
            continue
        if not isinstance(service, dict):
            continue
        for mount in service.get('volumes') or []:
            if isinstance(mount, str) and ':' in mount:
                cand = mount.split(':', 1)[0]
                if cand and '/' not in cand and not cand.startswith('.'):
                    active_logical.add(cand)
                    phys = _resolve_volume_names(project, cand, top_volumes)
                    active_physical.update(phys)
                    expected_exact.update(phys)
                    if cand in top_volumes and _volume_driver_retained(top_volumes.get(cand)):
                        has_external_or_unknown = True
                else:
                    has_external_or_unknown = True
                continue
            if not isinstance(mount, dict):
                has_external_or_unknown = True
                continue
            mtype = mount.get('type')
            if mtype == 'tmpfs':
                continue
            if mtype == 'bind':
                if not mount.get('source'):
                    has_external_or_unknown = True
                continue
            if mtype != 'volume':
                has_external_or_unknown = True
                continue
            src = mount.get('source')
            if not src:
                has_external_or_unknown = True
                continue
            vol_cfg = top_volumes.get(src)
            if _is_installer_private_volume(model, str(src), vol_cfg):
                continue
            active_logical.add(str(src))
            if _volume_driver_retained(vol_cfg):
                has_external_or_unknown = True
            phys = _resolve_volume_names(project, str(src), top_volumes)
            active_physical.update(phys)
            expected_exact.update(phys)

    for vol_key, vol_cfg in top_volumes.items():
        if _is_installer_private_volume(model, vol_key, vol_cfg):
            continue
        vol_phys = _resolve_volume_names(project, vol_key, top_volumes)
        is_excluded_only = (
            vol_key not in active_logical
            and not (vol_phys & active_physical)
            and (vol_key in ('postgres', 'mega2-postgres') or vol_key in excluded_sources)
        )
        if is_excluded_only:
            excluded_pg_names.update(vol_phys)
            excluded_pg_names.add(str(vol_key))
            excluded_pg_names.add(f'{project}_{vol_key}')
            continue
        if _volume_driver_retained(vol_cfg):
            has_external_or_unknown = True
        expected_exact.update(vol_phys)

    for src in ('postgres', 'mega2-postgres', *sorted(excluded_sources)):
        if src in active_logical or src in top_volumes:
            continue
        cand_names = {str(src), f'{project}_{src}'}
        if not (cand_names & active_physical):
            excluded_pg_names.update(cand_names)

    excluded_pg_names -= active_physical
    excluded_pg_names -= active_logical
    return expected_exact, has_external_or_unknown, excluded_pg_names


def _model_volume_identities(project, model, *, exclude_postgres=False, excluded_services=None):
    expected_exact, has_external_or_unknown, _ = _model_volume_identities_with_excluded(
        project, model, exclude_postgres=exclude_postgres, excluded_services=excluded_services
    )
    return expected_exact, has_external_or_unknown


def inspect_model_storage(project, model, values, *, excluded_services=None):
    vals = values or {}
    excluded = (
        _excluded_external_services(vals)
        if excluded_services is None
        else frozenset(excluded_services)
    )
    if retained_mounts(model, vals, strict_config=True, excluded_services=excluded):
        return True
    exclude_pg = bool(
        excluded
        or vals.get('database.mode') == 'external'
        or vals.get('database.external_mega2_url')
    )
    expected_exact, has_external, excluded_pg = _model_volume_identities_with_excluded(
        project, model, exclude_postgres=exclude_pg, excluded_services=excluded
    )
    if has_external:
        return True
    vol_names = tuple(v for v in PROJECT_VOLUMES if v != 'mega2-postgres') if exclude_pg else None
    return inspect_volumes(
        project,
        volume_names=vol_names,
        exact_names=expected_exact,
        excluded_names=excluded_pg if exclude_pg else None,
    )


def cli_state(args):
    from . import config_loader, options_schema as schema

    dry_run_explicit = None
    regen_explicit = None
    regen_set_explicit = None
    cli_ops = []
    secret_file_ops = []
    is_regen = False

    switch_flags = ('--print-config', '--dry-run', '--non-interactive', '--regenerate-secrets')
    value_flags = ('--mode', '-p', '--project-name', '--deploy-dir', '--set', '--secret-file')
    pending = iter(args)
    for arg in pending:
        flag, eq, value = arg.partition('=')
        if flag in switch_flags and not eq:
            if flag == '--dry-run':
                if dry_run_explicit is False:
                    raise Refusal('CONFLICTING_ARGUMENT')
                dry_run_explicit = True
            if flag == '--regenerate-secrets':
                if regen_explicit is False:
                    raise Refusal('CONFLICTING_ARGUMENT')
                regen_explicit = True
                is_regen = True
                cli_ops.append(('cli_flag', ('deployment.regenerate_secrets', True)))
            elif flag != '--print-config':
                cli_ops.append(('cli_flag', ('deployment.' + flag[2:].replace('-', '_'), True)))
            continue
        if flag not in value_flags:
            raise Refusal('UNKNOWN_ARGUMENT')
        if not eq:
            value = next(pending, None)
            if value is not None and value.startswith('-'):
                raise Refusal('MISSING_VALUE')
        elif value.startswith('--') or value in ('-p', '-h'):
            raise Refusal('MISSING_VALUE')
        if not value:
            raise Refusal('MISSING_VALUE')
        if flag == '--mode':
            cli_ops.append(('cli_flag', ('deployment.mode', value)))
        elif flag in ('-p', '--project-name'):
            cli_ops.append(('cli_flag', ('deployment.project_name', value)))
        elif flag == '--deploy-dir':
            cli_ops.append(('cli_flag', ('deployment.deploy_dir', value)))
        elif flag == '--set':
            key, sep, val = value.partition('=')
            canonical = schema.DEPRECATED_KEY_ALIASES.get(key, key)
            if not sep or canonical not in schema.OPTIONS or schema.OPTIONS[canonical]['secret'] or canonical == 'paths.secrets_dir':
                raise Refusal('INVALID_SET')
            if canonical == 'deployment.dry_run':
                try:
                    bval = bool(schema.coerce_value('deployment.dry_run', val, environ=os.environ))
                except schema.ConfigError as exc:
                    raise Refusal(exc.code) from exc
                if dry_run_explicit is not None and dry_run_explicit != bval:
                    raise Refusal('CONFLICTING_ARGUMENT')
                dry_run_explicit = bval
            elif canonical == 'deployment.regenerate_secrets':
                try:
                    rval = bool(schema.coerce_value('deployment.regenerate_secrets', val, environ=os.environ))
                except schema.ConfigError as exc:
                    raise Refusal(exc.code) from exc
                if regen_explicit is not None and regen_explicit != rval:
                    raise Refusal('CONFLICTING_ARGUMENT')
                if regen_set_explicit is not None and regen_set_explicit != rval:
                    raise Refusal('CONFLICTING_ARGUMENT')
                regen_set_explicit = rval
                if rval is False:
                    regen_explicit = False
            cli_ops.append(('set', value))
        elif flag == '--secret-file':
            key, sep, path = value.partition('=')
            canonical = schema.DEPRECATED_KEY_ALIASES.get(key, key)
            if not sep or not schema.OPTIONS.get(canonical, {}).get('secret'):
                raise Refusal('INVALID_SECRET_FILE')
            secret_val = checked(read_private(Path(path)).removesuffix('\n'))
            secret_file_ops.append((canonical, secret_val))
    try:
        saved_path = config_loader.resolve_saved_state_path(
            environ=os.environ,
            config_values=None,
            cli_ops=cli_ops,
        )
        effective_saved = (
            saved_path
            if config_loader.saved_state_exists(saved_path, environ=os.environ)
            else None
        )
        state = config_loader.load_state(
            saved_path=effective_saved,
            environ=os.environ,
            cli_ops=cli_ops,
            require_external_secrets=False,
        )
        for skey, sval in secret_file_ops:
            schema.apply_value(state, skey, sval, 'secret-file', environ=os.environ)
        schema.derive_values(state, environ=os.environ, require_external_secrets=False)
        is_print_cmd = '--print-config' in args
        is_dry_cmd = bool(state['values'].get('deployment.dry_run'))
        is_regen_cmd = bool(is_regen or state['values'].get('deployment.regenerate_secrets'))
        resolve_legacy_default_project(
            state,
            environ=os.environ,
            require_docker_inventory=(is_regen_cmd and not is_dry_cmd and not is_print_cmd),
        )
    except schema.ConfigError as exc:
        raise Refusal(exc.code) from exc
    values = state['values']
    if values.get('deployment.regenerate_secrets') and regen_explicit is not True:
        raise Refusal('CLI_FLAG_REQUIRED')
    if is_regen or values.get('deployment.regenerate_secrets'):
        state['regenerate_secrets'] = True
    root = require_derived_secrets_dir(values)
    if state['provenance'].get('database.mode') == 'default' and (root.exists() or root.is_symlink()):
        try:
            gen_doc = _read_generation(root)
        except Refusal:
            gen_doc = None
        if isinstance(gen_doc, dict) and gen_doc.get('database_mode') == 'external':
            schema.apply_value(state, 'database.mode', 'external', 'saved', environ=os.environ)
            schema.derive_values(state, environ=os.environ, require_external_secrets=False)
    if values.get('database.mode') == 'external' and not (state.get('regenerate_secrets') or _has_pending_wal(root)):
        try:
            schema.derive_values(state, environ=os.environ, require_external_secrets=True)
        except schema.ConfigError as exc:
            raise Refusal(exc.code) from exc
    return state, root


def _json_loads_unique(text):
    def unique(pairs):
        if len(pairs) != len(dict(pairs)):
            raise Refusal('CREDENTIAL_CONFLICT')
        return dict(pairs)
    return json.loads(text, object_pairs_hook=unique)


def _parse_json_compose(text):
    try:
        doc = _json_loads_unique(text)
    except json.JSONDecodeError as exc:
        raise Refusal('UNSUPPORTED_LEGACY_FORMAT') from exc
    if not isinstance(doc, dict) or not isinstance(doc.get('services'), dict):
        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
    return doc


def _expand_base_default(value):
    if '${' not in value:
        return value, False
    out = []
    i = 0
    n = len(value)
    while i < n:
        if value[i] == '$' and i + 1 < n and value[i + 1] == '{':
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if value[j] == '$' and j + 1 < n and value[j + 1] == '{':
                    depth += 1
                    j += 2
                    continue
                if value[j] == '}':
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if depth != 0:
                return value, False
            expr = value[i + 2 : j]
            match = re.fullmatch(r'([A-Za-z_][A-Za-z0-9_]*)(:?-)([\s\S]*)', expr)
            if not match:
                return value, False
            word = match.group(3)
            if '${' in word:
                word, ok = _expand_base_default(word)
                if not ok:
                    return value, False
            out.append(word)
            i = j + 1
            continue
        out.append(value[i])
        i += 1
    return ''.join(out), True


def _strip_yaml_comment(line):
    in_single = False
    in_double = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and line[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        elif in_double:
            if ch == '\\':
                i += 2
                continue
            if ch == '"':
                in_double = False
        else:
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch == '#' and (i == 0 or line[i - 1].isspace()):
                return line[:i].rstrip()
        i += 1
    return line


def _parse_yaml_scalar(raw_val, *, allow_base_defaults=False):
    value = raw_val.strip()
    if not value:
        return ''
    if value.startswith('"'):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError as exc:
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT') from exc
        if not isinstance(decoded, str):
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
        value = decoded
    elif value.startswith("'") and value.endswith("'") and len(value) >= 2:
        value = value[1:-1].replace("''", "'")
    elif ' #' in value or value.startswith(('*', '&', '!', '|', '>', '{', '[')):
        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
    if '${' in value:
        if allow_base_defaults:
            expanded, ok = _expand_base_default(value)
            if not ok:
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            if not expanded:
                return None
            return expanded
        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
    return value


def _split_inline_yaml_pairs(inner):
    items = []
    buf = []
    in_single = False
    in_double = False
    brace_depth = 0
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and inner[i + 1] == "'":
                    buf.append(inner[i + 1])
                    i += 2
                    continue
                in_single = False
        elif in_double:
            buf.append(ch)
            if ch == '\\' and i + 1 < n:
                buf.append(inner[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
        else:
            if ch == "'":
                in_single = True
                buf.append(ch)
            elif ch == '"':
                in_double = True
                buf.append(ch)
            elif ch in ('{', '['):
                if i > 0 and buf[-1] == '$':
                    brace_depth += 1
                    buf.append(ch)
                else:
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            elif ch == '}' and brace_depth > 0:
                brace_depth -= 1
                buf.append(ch)
            elif ch == ',' and brace_depth == 0:
                items.append(''.join(buf))
                buf = []
                i += 1
                continue
            else:
                buf.append(ch)
        i += 1
    if in_single or in_double or brace_depth != 0:
        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
    tail = ''.join(buf).strip()
    if tail:
        items.append(tail)
    elif items:
        # Trailing comma is valid in JSON-style? Reject empty entries between commas.
        pass
    return items


def _parse_inline_yaml_map(rest, *, allow_base_defaults=False):
    clean = _strip_yaml_comment(rest).strip()
    if not (clean.startswith('{') and clean.endswith('}')):
        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
    inner = clean[1:-1].strip()
    if not inner:
        return []
    out = []
    seen_keys = set()
    for raw_item in _split_inline_yaml_pairs(inner):
        item = raw_item.strip()
        if not item:
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
        in_s = False
        in_d = False
        colon_idx = -1
        for idx, ch in enumerate(item):
            if in_s:
                if ch == "'":
                    in_s = False
            elif in_d:
                if ch == '\\':
                    continue
                if ch == '"':
                    in_d = False
            else:
                if ch == "'":
                    in_s = True
                elif ch == '"':
                    in_d = True
                elif ch == ':':
                    colon_idx = idx
                    break
        if colon_idx <= 0:
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
        raw_k = item[:colon_idx].strip()
        raw_v = item[colon_idx + 1:].strip()
        if raw_k.startswith('"') and raw_k.endswith('"'):
            try:
                key = json.loads(raw_k)
            except json.JSONDecodeError as exc:
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT') from exc
        elif raw_k.startswith("'") and raw_k.endswith("'") and len(raw_k) >= 2:
            key = raw_k[1:-1].replace("''", "'")
        else:
            key = raw_k
        if not isinstance(key, str) or not re.fullmatch(r'[A-Z_0-9]+', key):
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
        if key in seen_keys:
            raise Refusal('CREDENTIAL_CONFLICT')
        seen_keys.add(key)
        if key not in SERVICE_KEYS:
            continue
        val = _parse_yaml_scalar(raw_v, allow_base_defaults=allow_base_defaults)
        if val is not None:
            out.append((key, val))
    return out


def _parse_base_env_file_pairs(raw_text, fmt):
    pairs = {}
    for line in raw_text.split('\n'):
        if fmt == 'raw':
            if not line:
                continue
        else:
            if not line.strip() or line.lstrip().startswith('#'):
                continue
        key, sep, value = line.partition('=')
        if not sep or not re.fullmatch(r'[A-Z_][A-Z_0-9]*', key):
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
        if key in SERVICE_KEYS:
            if fmt is None and (value.startswith(("'", '"')) or '$' in value):
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            pairs[key] = checked(value)
        else:
            pairs[key] = value
    return pairs


def _resolve_env_file_specs(spec_env_file, *, root, sources=None, norm_svc='', base_dir=None):
    if root is None and base_dir is None:
        return []
    if isinstance(spec_env_file, str):
        items = [spec_env_file]
    elif isinstance(spec_env_file, list):
        items = spec_env_file
    else:
        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
    root_abs = Path(os.path.abspath(os.fspath(root))) if root is not None else None
    base_abs = Path(os.path.abspath(os.fspath(base_dir))) if base_dir is not None else None
    root_canon = _canonical_path(root_abs) if root_abs is not None else None
    base_canon = _canonical_path(base_abs) if base_abs is not None else None
    resolved = []
    for item in items:
        if isinstance(item, str):
            raw_path, fmt, req = item, None, True
        elif isinstance(item, dict):
            if set(item) - {'path', 'format', 'required'}:
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            raw_path = item.get('path')
            fmt = item.get('format')
            req = item.get('required', True)
            if not isinstance(raw_path, str) or not raw_path or not isinstance(req, bool) or fmt not in (None, 'raw'):
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
        else:
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
        if re.search(r'\$(?!\$)', raw_path.replace('$$', '')):
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
        unescaped = raw_path.replace('$$', '$')
        if base_abs is not None:
            cand = Path(unescaped) if os.path.isabs(unescaped) else (base_abs / unescaped)
            cand_abs = Path(os.path.abspath(os.fspath(cand)))
            if cand_abs.suffix != '.env' and cand_abs.name != '.env':
                raise Refusal('UNSAFE_CREDENTIAL_FILE')
            cand_parent_canon = _canonical_path(cand_abs.parent)
            in_base = cand_parent_canon == base_canon or base_canon in cand_parent_canon.parents
            in_root = root_canon is not None and (cand_parent_canon == root_canon or root_canon in cand_parent_canon.parents)
            if not in_base and not in_root:
                raise Refusal('UNSAFE_CREDENTIAL_FILE')
            if in_base:
                _assert_safe_path(base_abs)
            if in_root:
                _assert_safe_path(root_abs)
            _assert_safe_path(cand_abs)
            if not os.path.lexists(cand_abs):
                if not req:
                    if sources is not None:
                        sources[f'base_env_file:{norm_svc}:{cand_abs}'] = None
                    continue
                raise Refusal('LEGACY_CREDENTIAL_MISSING')
            info, handle = _open_regular(cand_abs)
            if (info.st_mode & 0o022) != 0:
                handle.close()
                raise Refusal('UNSAFE_CREDENTIAL_FILE')
            with handle:
                if not os.path.samestat(info, os.fstat(handle.fileno())):
                    raise Refusal('CREDENTIAL_CHANGED')
                raw_text = handle.read()
            if sources is not None:
                sources[f'base_env_file:{norm_svc}:{cand_abs}'] = hashlib.sha256(raw_text.encode('utf-8')).hexdigest()
            pairs = _parse_base_env_file_pairs(raw_text, fmt)
            resolved.append((cand_abs, req, pairs, fmt))
        else:
            cand = Path(unescaped) if os.path.isabs(unescaped) else (root / unescaped)
            cand_abs = Path(os.path.abspath(os.fspath(cand)))
            if cand_abs.suffix != '.env':
                raise Refusal('UNSAFE_CREDENTIAL_FILE')
            if cand_abs.parent != root_abs:
                if _canonical_path(cand_abs.parent) != root_canon:
                    raise Refusal('UNSAFE_CREDENTIAL_FILE')
                _assert_safe_path(root_abs)
            _assert_safe_path(cand_abs)
            if not os.path.lexists(cand_abs):
                if not req:
                    continue
                raise Refusal('LEGACY_CREDENTIAL_MISSING')
            raw_text = read_private(cand_abs)
            if sources is not None:
                sources[f'env_file:{norm_svc}:{cand_abs.name}'] = hashlib.sha256(raw_text.encode('utf-8')).hexdigest()
            pairs = read_env(cand_abs)
            resolved.append((cand_abs, req, pairs, fmt))
    return resolved


def _iter_env_file_entries(spec_env_file, norm_svc, *, root, sources=None, base_dir=None):
    seen_vals = {}
    for _cand_abs, _req, pairs, _fmt in _resolve_env_file_specs(
        spec_env_file, root=root, sources=sources, norm_svc=norm_svc, base_dir=base_dir
    ):
        for key, value in pairs.items():
            if key in SERVICE_KEYS:
                if base_dir is None and seen_vals.setdefault(key, value) != value:
                    raise Refusal('CREDENTIAL_CONFLICT')
                yield norm_svc, key, value


def _unquote_yaml_key(raw):
    raw = raw.strip()
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        try:
            val = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT') from exc
    elif raw.startswith("'") and raw.endswith("'") and len(raw) >= 2:
        val = raw[1:-1].replace("''", "'")
    else:
        return raw
    if not isinstance(val, str) or not val:
        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
    return val


def _parse_compose_layers(text, *, allow_base_defaults=False, include_nonsecret_env=False,
                          reject_unpreserved_yaml=False, retire_services=(),
                          preserve_service_aliases=False):
    if text.lstrip().startswith('{'):
        doc = _parse_json_compose(text)
        if 'include' in doc:
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
        declared_svcs = []
        env_files_by_svc = {}
        env_vars_by_svc = {}
        for svc_name, spec in doc['services'].items():
            if not isinstance(spec, dict) or 'extends' in spec:
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            norm_svc = svc_name if preserve_service_aliases else ('megaui-next' if svc_name == 'website-next' else svc_name)
            if norm_svc not in declared_svcs:
                declared_svcs.append(norm_svc)
            if spec.get('env_file') is not None:
                ef_val = spec.get('env_file')
                ef_list = [ef_val] if isinstance(ef_val, str) else ef_val
                if not isinstance(ef_list, list):
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                env_files_by_svc.setdefault(norm_svc, []).extend(ef_list)
            env = spec.get('environment')
            if env is None:
                continue
            if isinstance(env, dict):
                items = env.items()
            elif isinstance(env, list):
                parsed_items = []
                for entry in env:
                    if not isinstance(entry, str) or '=' not in entry:
                        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                    k, v = entry.split('=', 1)
                    parsed_items.append((k, v))
                items = parsed_items
            else:
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            for key, value in items:
                if not include_nonsecret_env and key not in SERVICE_KEYS:
                    continue
                if isinstance(value, str) and allow_base_defaults and '${' in value:
                    expanded, ok = _expand_base_default(value)
                    if not ok:
                        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                    if not expanded:
                        continue
                    value = expanded
                env_vars_by_svc.setdefault(norm_svc, []).append((key, value))
        return declared_svcs, env_files_by_svc, env_vars_by_svc

    services_indent = None
    svc_indent = None
    prop_indent = None
    current_svc = ''
    env_indent = None
    env_file_indent = None
    top_volumes_indent = None
    top_anchor_indent = None
    top_anchor_name = ''
    top_anchor_seen = set()
    top_skip_indent = None
    base_env_anchors = {}
    declared_svcs = []
    env_files_by_svc = {}
    env_vars_by_svc = {}
    current_ef_item = None
    retire_set = set(retire_services)
    seen_top_keys = set()
    seen_raw_svcs = set()
    seen_svc_props = set()
    seen_env_keys = set()

    def _flush_ef_item():
        nonlocal current_ef_item
        if current_ef_item is not None and current_svc:
            env_files_by_svc.setdefault(current_svc, []).append(current_ef_item)
            current_ef_item = None

    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        depth = len(line) - len(line.lstrip())
        clean = _strip_yaml_comment(line).strip()
        if not clean:
            continue
        if env_indent is not None and depth <= env_indent:
            env_indent = None
        if env_file_indent is not None and depth <= env_file_indent:
            _flush_ef_item()
            env_file_indent = None
        if svc_indent is not None and depth <= svc_indent:
            _flush_ef_item()
            prop_indent = None
            svc_indent = None
            current_svc = ''
        if services_indent is not None and depth <= services_indent:
            _flush_ef_item()
            prop_indent = None
            services_indent = None
        if top_volumes_indent is not None and depth <= top_volumes_indent:
            top_volumes_indent = None
        if top_anchor_indent is not None and depth <= top_anchor_indent:
            top_anchor_indent = None
            top_anchor_name = ''
            top_anchor_seen = set()
        if top_skip_indent is not None and depth <= top_skip_indent:
            top_skip_indent = None
        if top_skip_indent is not None:
            continue
        if top_anchor_indent is not None:
            stripped_line = line.strip()
            match = re.fullmatch(
                r'([A-Z_0-9]+|"(?:[^"\\]|\\.)*"|\'(?:[^\']|\'\')*\')\s*[:=]\s*(.+)',
                stripped_line,
            )
            if not match:
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            raw_key, raw_val = match.groups()
            key = _unquote_yaml_key(raw_key)
            if not re.fullmatch(r'[A-Z_0-9]+', key):
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            if key in top_anchor_seen:
                raise Refusal('CREDENTIAL_CONFLICT')
            top_anchor_seen.add(key)
            val = _parse_yaml_scalar(raw_val, allow_base_defaults=allow_base_defaults)
            if val is not None:
                base_env_anchors[top_anchor_name].append((key, val))
            continue
        if top_volumes_indent is not None:
            if reject_unpreserved_yaml:
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            continue
        if env_indent is not None:
            stripped_line = line.strip()
            is_list_item = stripped_line.startswith('- ')
            match = re.fullmatch(
                r'(?:-\s*)?([A-Z_0-9]+|"(?:[^"\\]|\\.)*"|\'(?:[^\']|\'\')*\')\s*[:=]\s*(.+)',
                stripped_line,
            )
            if not match:
                if clean.startswith('- '):
                    item_s = _parse_yaml_scalar(stripped_line[2:].strip(), allow_base_defaults=allow_base_defaults)
                    if isinstance(item_s, str) and '=' in item_s:
                        k_raw, v_raw = item_s.split('=', 1)
                        key = k_raw.strip()
                        if not re.fullmatch(r'[A-Z_0-9]+', key):
                            raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                        if include_nonsecret_env or key in SERVICE_KEYS:
                            env_vars_by_svc.setdefault(current_svc, []).append((key, v_raw))
                        continue
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            raw_key, raw_val = match.groups()
            key = _unquote_yaml_key(raw_key)
            if not re.fullmatch(r'[A-Z_0-9]+', key):
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            if not is_list_item:
                if key in seen_env_keys:
                    raise Refusal('CREDENTIAL_CONFLICT')
                seen_env_keys.add(key)
            if not include_nonsecret_env and key not in SERVICE_KEYS:
                continue
            val = _parse_yaml_scalar(raw_val, allow_base_defaults=allow_base_defaults)
            if val is not None:
                env_vars_by_svc.setdefault(current_svc, []).append((key, val))
            continue
        if env_file_indent is not None:
            if clean.startswith('- '):
                _flush_ef_item()
                item_str = clean[2:].strip()
                if ':' in item_str:
                    k_raw, v_raw = item_str.split(':', 1)
                    k_unq = _unquote_yaml_key(k_raw)
                    if k_unq in ('path', 'format', 'required'):
                        val_parsed = _parse_yaml_scalar(v_raw, allow_base_defaults=False)
                        current_ef_item = {k_unq: (True if val_parsed == 'true' else False if val_parsed == 'false' else val_parsed)}
                        continue
                val_parsed = _parse_yaml_scalar(item_str, allow_base_defaults=False)
                env_files_by_svc.setdefault(current_svc, []).append(val_parsed)
            elif current_ef_item is not None and ':' in clean:
                k, v = clean.split(':', 1)
                ef_k = _unquote_yaml_key(k)
                if ef_k in current_ef_item:
                    raise Refusal('CREDENTIAL_CONFLICT')
                val_parsed = _parse_yaml_scalar(v, allow_base_defaults=False)
                current_ef_item[ef_k] = (True if val_parsed == 'true' else False if val_parsed == 'false' else val_parsed)
            else:
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            continue
        if services_indent is None:
            if ':' in clean and not clean.startswith('- '):
                raw_top, rest_top = clean.split(':', 1)
                top_key = _unquote_yaml_key(raw_top)
                if top_key in seen_top_keys:
                    raise Refusal('CREDENTIAL_CONFLICT')
                seen_top_keys.add(top_key)
                if top_key == 'include':
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                if reject_unpreserved_yaml and depth == 0 and top_key not in ('services', 'volumes', 'name'):
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                if allow_base_defaults and not reject_unpreserved_yaml and depth == 0 and top_key.startswith('x-'):
                    rest_ext = rest_top.strip()
                    if rest_ext.startswith('&'):
                        anchor_name = rest_ext[1:].strip()
                        if not re.fullmatch(r'[A-Za-z0-9_.-]+', anchor_name):
                            raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                        if anchor_name in base_env_anchors:
                            raise Refusal('CREDENTIAL_CONFLICT')
                        base_env_anchors[anchor_name] = []
                        top_anchor_indent = depth
                        top_anchor_name = anchor_name
                        top_anchor_seen = set()
                        continue
                    if not rest_ext:
                        top_skip_indent = depth
                        continue
                if top_key == 'volumes' and depth == 0:
                    rest_vol = rest_top.strip()
                    if reject_unpreserved_yaml and rest_vol not in ('', '{}'):
                        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                    if not rest_vol:
                        top_volumes_indent = depth
                if top_key == 'services':
                    if rest_top.strip():
                        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                    services_indent = depth
        elif svc_indent is None:
            if not clean.endswith(':') or clean.startswith('- '):
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            svc_indent = depth
            prop_indent = None
            raw_svc = _unquote_yaml_key(clean[:-1])
            if raw_svc in seen_raw_svcs:
                raise Refusal('CREDENTIAL_CONFLICT')
            seen_raw_svcs.add(raw_svc)
            seen_svc_props = set()
            current_svc = raw_svc if preserve_service_aliases else ('megaui-next' if raw_svc == 'website-next' else raw_svc)
            if current_svc not in declared_svcs:
                declared_svcs.append(current_svc)
        else:
            if prop_indent is None:
                prop_indent = depth
            if depth > prop_indent:
                continue
            if ':' not in clean or clean.startswith('- '):
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            raw_prop, rest_prop = clean.split(':', 1)
            prop_key = _unquote_yaml_key(raw_prop)
            if prop_key in seen_svc_props:
                raise Refusal('CREDENTIAL_CONFLICT')
            seen_svc_props.add(prop_key)
            rest = rest_prop.strip()
            if prop_key in ('extends', '<<'):
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            if reject_unpreserved_yaml and current_svc not in retire_set:
                if prop_key not in ('environment', 'env_file', 'image', 'entrypoint'):
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                if prop_key == 'entrypoint' and current_svc != 'rustfs-init':
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            if prop_key == 'environment':
                if not rest:
                    env_indent = depth
                    seen_env_keys = set()
                elif rest.startswith('{'):
                    for key, val in _parse_inline_yaml_map(rest, allow_base_defaults=allow_base_defaults):
                        if include_nonsecret_env or key in SERVICE_KEYS:
                            env_vars_by_svc.setdefault(current_svc, []).append((key, val))
                elif allow_base_defaults and not reject_unpreserved_yaml and rest.startswith('*'):
                    alias_name = rest[1:].strip()
                    if alias_name not in base_env_anchors:
                        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                    for key, val in base_env_anchors[alias_name]:
                        if include_nonsecret_env or key in SERVICE_KEYS:
                            env_vars_by_svc.setdefault(current_svc, []).append((key, val))
                else:
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            elif prop_key == 'env_file':
                if not rest:
                    env_file_indent = depth
                elif rest.startswith('[') or rest.startswith('{'):
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                else:
                    env_files_by_svc.setdefault(current_svc, []).append(_parse_yaml_scalar(rest, allow_base_defaults=False))
    _flush_ef_item()
    return declared_svcs, env_files_by_svc, env_vars_by_svc


def _compose_layer_items(text, *, allow_base_defaults=False, root=None, resolve_env_files=False, sources=None, base_dir=None):
    # Accept generated JSON and literal environment/env_file bindings with Compose precedence.
    declared_svcs, env_files_by_svc, env_vars_by_svc = _parse_compose_layers(
        text, allow_base_defaults=allow_base_defaults
    )
    for svc_name in declared_svcs:
        if resolve_env_files and svc_name in env_files_by_svc:
            for svc, key, value in _iter_env_file_entries(
                env_files_by_svc[svc_name], svc_name, root=root, sources=sources, base_dir=base_dir
            ):
                yield svc, key, value, True
        for key, value in env_vars_by_svc.get(svc_name, ()):
            yield svc_name, key, value, False


def _inline_val_matches_saved(key, value, saved, *, service=None, address=None, expected_ports=None):
    aliases = {k: field for mapping in BINDINGS.values() for k, field in mapping.items()}
    try:
        raw = checked(value)
        if re.search(r'\$(?!\$)', raw.replace('$$', '')):
            return False
        unescaped = raw.replace('$$', '$')
        if key in DB_KEYS:
            expected_db = EXPECTED_DB_BY_SERVICE_KEY.get((service, key)) if service else None
            if expected_db is None:
                return False
            uri = urlsplit(unescaped)
            ports_for_uri = {5432} if (expected_ports is not None and uri.hostname == 'postgres') else expected_ports
            return bool(
                saved and PG in saved
                and local_dsn_matches(unescaped, saved[PG], address=address, database=expected_db, expected_ports=ports_for_uri)
            )
        field = aliases.get(key)
        return bool(field and saved and saved.get(field) == unescaped)
    except Refusal:
        return False


def _compose_overlay_noncanonical(root, expected_services, *, allow_matching_adopted_inline=False,
                                  saved=None, has_complete_marker=False, check_gateway=True,
                                  require_all_expected=False, address=None, expected_ports=None):
    root = Path(root)
    root_canon = _canonical_path(root)
    expected_set = set(expected_services)
    eff_ports = expected_ports
    eff_addr = address
    if eff_ports is None:
        eff_ports = _compose_pg_expected_ports(root / 'deploy-local.compose.yml')
    if eff_ports is not None:
        eff_addr = None
    elif eff_addr is None and allow_matching_adopted_inline:
        saved_loopback_ports = {
            urlsplit(checked(d)).port or 5432
            for d in _surviving_dsns(root)
            if (urlsplit(checked(d)).hostname or '').lower() in ('127.0.0.1', 'localhost', '::1')
        }
        if saved_loopback_ports:
            eff_ports = saved_loopback_ports
    if check_gateway:
        gw_path = root / 'gateway.json'
        if os.path.lexists(gw_path):
            try:
                gw_text = read_private(gw_path)
                gw_items = list(_compose_layer_items(gw_text, allow_base_defaults=False, root=root, resolve_env_files=True))
            except Refusal:
                return True
            for svc, key, value, is_raw in gw_items:
                if key not in SERVICE_KEYS:
                    continue
                if is_raw or not allow_matching_adopted_inline:
                    return True
                if not _inline_val_matches_saved(key, value, saved, service=svc, address=eff_addr, expected_ports=eff_ports):
                    return True
    cmp_path = root / 'deploy-local.compose.yml'
    if not os.path.lexists(cmp_path):
        return False
    try:
        cmp_text = read_regular_text(cmp_path)
        declared_svcs, env_files_by_svc, env_vars_by_svc = _parse_compose_layers(
            cmp_text, allow_base_defaults=False
        )
    except Refusal:
        return True
    has_any_env_file = any(env_files_by_svc.values())
    has_inline = any(key in SERVICE_KEYS for items in env_vars_by_svc.values() for key, _v in items)
    if has_inline:
        if not allow_matching_adopted_inline or has_any_env_file:
            return True
        for svc, items in env_vars_by_svc.items():
            for key, value in items:
                if key in SERVICE_KEYS and not _inline_val_matches_saved(key, value, saved, service=svc, address=eff_addr, expected_ports=eff_ports):
                    return True
    if not declared_svcs:
        return True
    if allow_matching_adopted_inline and not has_any_env_file:
        return False
    if has_complete_marker and not has_any_env_file and not (set(declared_svcs) & expected_set):
        return False
    matched_canonical = set()
    for svc in declared_svcs:
        raw_spec = env_files_by_svc.get(svc)
        if raw_spec is not None:
            try:
                entries = _resolve_env_file_specs(raw_spec, root=root, norm_svc=svc)
            except Refusal:
                return True
        else:
            entries = []
        if svc in expected_set:
            if not _is_canonical_service_env_entry(entries, root_canon, svc):
                return True
            matched_canonical.add(svc)
        elif entries:
            return True
    if has_complete_marker and set(declared_svcs) == {'megaui-next'} and matched_canonical == {'megaui-next'}:
        return False
    if not matched_canonical:
        return True
    if require_all_expected:
        mandatory_svcs = expected_set - {'rustfs-init', 'website-db-init'}
        if mandatory_svcs - matched_canonical:
            return True
        if not has_complete_marker and matched_canonical != expected_set:
            return True
    elif not has_complete_marker and not matched_canonical:
        return True
    return False


def _legacy_service_envs(text, *, allow_base_defaults=False):
    for svc, key, value, _is_raw in _compose_layer_items(text, allow_base_defaults=allow_base_defaults):
        yield svc, key, value


LEGACY = {'rustfs-secret': S3, 'rustfs-access': ACCESS, 'postgres-password': PG,
          'admin-token': ADMIN, 'auth-secret': AUTH, 'collab-token': COLLAB,
          'mail-token': MAIL, 'push-token': 'secrets.push_token'}
LEGACY_ARTIFACTS = ('deploy-local.compose.yml', 'gateway.json', 'test-account.json',
                    'postgres-password', 'rustfs-access')


def legacy_pairs(text):
    for _svc, key, value in _legacy_service_envs(text):
        yield key, value


def _project_has_containers(project, *, raise_on_error=False):
    try:
        out = quiet(['docker', 'ps', '-aq', '--filter', 'label=com.docker.compose.project=' + project])
    except Refusal:
        if raise_on_error:
            raise
        return False
    return bool(out.strip())


def _compose_has_service_keys(path):
    if not (path.exists() or path.is_symlink()):
        return False
    try:
        text = read_private(path)
        return any(key in SERVICE_KEYS for _svc, key, _val in _legacy_service_envs(text, allow_base_defaults=False))
    except Refusal:
        return True


def _has_legacy_evidence(root, *, existing=False, ignore_files=None, raise_on_probe_error=False):
    root = Path(root)
    ignored = set(ignore_files or ())
    if _verified_managed_pending_push_token(root):
        ignored.add('push-token')
    verified_gw = _verified_managed_pending_gateway_keys(root, ignore_files=ignored)
    if verified_gw:
        ignored.update(verified_gw)
    if any(name not in ignored and ((root / name).exists() or (root / name).is_symlink())
           for name in LEGACY_ARTIFACTS if name != 'deploy-local.compose.yml'):
        return True
    if 'deploy-local.compose.yml' not in ignored:
        compose_path = root / 'deploy-local.compose.yml'
        if compose_path.exists() or compose_path.is_symlink():
            if (_compose_has_service_keys(compose_path)
                    or existing
                    or _project_has_containers(root.name, raise_on_error=raise_on_probe_error)):
                return True
    if any(name not in ignored and ((root / name).exists() or (root / name).is_symlink()) for name in LEGACY):
        return bool(existing or _project_has_containers(root.name, raise_on_error=raise_on_probe_error))
    return False


def _inline_legacy_secrets(root, ignore_files=None):
    """True when Compose or gateway overlays themselves contain service secrets."""
    root = Path(root)
    ignored = set(ignore_files or ())
    for name in ('deploy-local.compose.yml', 'gateway.json'):
        if name in ignored:
            continue
        path = root / name
        if not (path.exists() or path.is_symlink()):
            continue
        try:
            text = read_private(path)
            if any(key in SERVICE_KEYS for _svc, key, _val in _legacy_service_envs(text, allow_base_defaults=False)):
                return True
        except Refusal:
            continue
    return False


def _has_project_credential_evidence(root, *, ignore_files=None):
    root = Path(root)
    if not root.exists():
        return False
    ignored = set(ignore_files or ())
    if _read_generation(root) is not None:
        return True
    if any(name not in ignored and ((root / name).exists() or (root / name).is_symlink())
           for name in (*LEGACY, 'test-account.json', *LEGACY_ARTIFACTS)):
        return True
    if any((root / f'{svc}.env').exists() or (root / f'{svc}.env').is_symlink()
           for svc in MANAGED_ENV_SERVICES):
        return True
    if any(p.name not in ignored for p in root.glob('*.env')):
        return True
    return False


def _should_adopt_legacy(root, *, existing=False, ignore_files=None, raise_on_probe_error=False):
    """Adopt inline legacy secrets, or leftover artifacts/keys plus retained storage."""
    root = Path(root)
    if not root.exists():
        return False
    if _inline_legacy_secrets(root, ignore_files=ignore_files):
        return True
    ignored = set(ignore_files or ())
    if _verified_managed_pending_push_token(root):
        ignored.add('push-token')
    verified_gw = _verified_managed_pending_gateway_keys(root, ignore_files=ignored)
    if verified_gw:
        ignored.update(verified_gw)
    has_keys = any(name not in ignored and ((root / name).exists() or (root / name).is_symlink())
                   for name in (*LEGACY, 'test-account.json'))
    if not (has_keys or _has_legacy_evidence(root, existing=existing, ignore_files=ignored)):
        return False
    return bool(existing or _project_has_containers(root.name, raise_on_error=raise_on_probe_error))


def _infer_legacy_platform(overlay_text, gateway_doc):
    platforms = set()
    if isinstance(gateway_doc, dict):
        nginx = (gateway_doc.get('services') or {}).get('nginx') or {}
        if nginx.get('network_mode') == 'host':
            platforms.add('linux')
        elif nginx.get('ports'):
            platforms.add('macos-orbstack')
    if overlay_text:
        if re.search(r'^\s*network_mode:\s*["\']?host["\']?\s*$', overlay_text, re.M) or '"network_mode": "host"' in overlay_text:
            platforms.add('linux')
        if '.orb.local' in overlay_text:
            platforms.add('macos-orbstack')
        if re.search(r'@127\.0\.0\.1:\d+/', overlay_text):
            platforms.add('linux')
        if re.search(r'@postgres:\d+/', overlay_text):
            platforms.add('macos-orbstack')
    if len(platforms) == 1:
        return next(iter(platforms))
    return None


def _infer_legacy_mode(root, mode, overlay_text, gateway_doc):
    if mode in ('megaui', 'storage-only'):
        return mode
    if isinstance(gateway_doc, dict):
        svcs = gateway_doc.get('services') or {}
        if any(k in svcs for k in ('megaui-next', 'website-next', 'megaui-collab')):
            return 'megaui'
    if overlay_text and any(tok in overlay_text for tok in ('megaui-next', 'website-next', 'megaui-collab')):
        return 'megaui'
    if any((root / name).exists() for name in ('admin-token', 'auth-secret', 'collab-token', 'mail-token')):
        return 'megaui'
    if (root / 'push-token').exists():
        return 'storage-only'
    return None


def _resolve_base_compose(root, mode, overlay_text, gateway_doc, base_compose=None):
    root = Path(root)
    ignored = {
        str((root / 'deploy-local.compose.yml').resolve()),
        str((root / 'gateway.json').resolve()),
        str((root / 'gateway-meta.json').resolve()),
    }
    if base_compose:
        cand = Path(base_compose)
        if str(cand.resolve()) not in ignored:
            _assert_safe_path(cand)
            if cand.is_file():
                return cand
    # Check running/existing project container config_files label if Docker is reachable.
    try:
        cids = quiet(['docker', 'ps', '-aq', '--filter', 'label=com.docker.compose.project=' + root.name]).splitlines()
    except Refusal:
        cids = []
    label_candidates = []
    for cid in cids:
        cid = cid.strip()
        if not cid:
            continue
        try:
            raw_files = quiet(['docker', 'inspect', '--format',
                               '{{ index .Config.Labels "com.docker.compose.project.config_files" }}', cid]).strip()
        except Refusal:
            continue
        for item in raw_files.split(','):
            item = item.strip()
            if not item:
                continue
            p = Path(item)
            if p.name in ('override.yml', 'previous-override.yml', 'bootstrap-cedar.yml',
                          'dlwb-override.yml', 'dl06-labels.yml', 'gateway.json', 'gateway-meta.json',
                          'deploy-local.compose.yml'):
                continue
            try:
                _assert_safe_path(p)
            except Refusal:
                continue
            if p.is_file() and str(p.resolve()) not in ignored and str(p.resolve()) not in [str(x.resolve()) for x in label_candidates]:
                label_candidates.append(p)
    if len(label_candidates) > 1:
        raise Refusal('CREDENTIAL_CONFLICT')
    if len(label_candidates) == 1:
        return label_candidates[0]
    # Check downloaded official compose templates in $DEPLOY_DIR when root is $DEPLOY_DIR/secrets/$PROJECT.
    if root.parent.name == 'secrets':
        deploy_dir = root.parents[1]
        eff_mode = _infer_legacy_mode(root, mode, overlay_text, gateway_doc)
        plat = _infer_legacy_platform(overlay_text, gateway_doc)
        candidates = []
        for tpl in OFFICIAL_TEMPLATES:
            if eff_mode and f'-{eff_mode}-compose.yml' not in tpl:
                continue
            if plat and not tpl.startswith(f'{plat}-'):
                continue
            cand = deploy_dir / tpl
            try:
                _assert_safe_path(cand)
            except Refusal:
                continue
            if cand.is_file():
                candidates.append(cand)
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            raise Refusal('LEGACY_CREDENTIAL_MISSING')
    return None


def _gateway_entrypoint_access_id(gateway_doc):
    if not isinstance(gateway_doc, dict):
        return None
    entry = ((gateway_doc.get('services') or {}).get('rustfs-init') or {}).get('entrypoint')
    if isinstance(entry, list):
        entry = ' '.join(str(x) for x in entry)
    if not isinstance(entry, str):
        return None
    m = re.search(r'/usr/bin/rc\s+alias\s+set\s+\S+\s+\S+\s+([A-Za-z0-9._-]+)\s+["\']?\$\$RUSTFS_SECRET_KEY["\']?', entry)
    if m and not m.group(1).startswith('$'):
        return m.group(1)
    return None


def _legacy_read_with_sources(root, *, mode=None, base_compose=None, ignore_files=None, address=None):
    root = Path(root)
    ignored = set(ignore_files or ())
    aliases = {key: field for mapping in BINDINGS.values() for key, field in mapping.items()}
    result = {}
    sources = {}

    def add(field, value):
        if result.setdefault(field, checked(value)) != value:
            raise Refusal('CREDENTIAL_CONFLICT')

    overlay_text = None
    gateway_doc = None
    overlay_envs = []
    gateway_envs = []

    for name in ('deploy-local.compose.yml', 'gateway.json'):
        path = root / name
        if not path.exists() and not path.is_symlink():
            continue
        text = read_private(path)
        sources[name] = hashlib.sha256(text.encode('utf-8')).hexdigest()
        parsed = list(_compose_layer_items(text, allow_base_defaults=False, root=root, resolve_env_files=True, sources=sources))
        if name == 'deploy-local.compose.yml':
            overlay_text = text
            overlay_envs = parsed
        else:
            gateway_envs = parsed
            if text.lstrip().startswith('{'):
                gateway_doc = _parse_json_compose(text)

    for name in ('test-account.json', *LEGACY):
        if name in ignored:
            continue
        path = root / name
        if not path.exists() and not path.is_symlink():
            continue
        text = read_private(path)
        sources[name] = hashlib.sha256(text.encode('utf-8')).hexdigest()
        if name in LEGACY:
            add(LEGACY[name], text.removesuffix('\n'))
        else:
            try:
                doc = _json_loads_unique(text)
            except json.JSONDecodeError as exc:
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT') from exc
            if not isinstance(doc, dict):
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            for key in ('username', 'email', 'password', 'http_token'):
                if key in doc:
                    val = doc[key]
                    if isinstance(val, str) and val:
                        add('test.' + key, val)
                    elif val is not None and not isinstance(val, str):
                        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')

    direct_fields = set(result)
    for _svc, key, _value, _is_raw in (*overlay_envs, *gateway_envs):
        if key in DB_KEYS:
            direct_fields.add(PG)
        elif key in aliases:
            direct_fields.add(aliases[key])
    eff_mode = _infer_legacy_mode(root, mode, overlay_text, gateway_doc) or 'storage-only'
    need_base = bool(base_compose) or bool(set(required(eff_mode)) - direct_fields) or not (root / 'deploy-local.compose.yml').exists()

    effective_services = {}
    compose_pg_ports = None
    if overlay_text and overlay_text.lstrip().startswith('{'):
        ov_ports = {p for _ip, p in _extract_postgres_published_ports(_parse_json_compose(overlay_text))}
        if ov_ports:
            compose_pg_ports = ov_ports
    resolved_base = _resolve_base_compose(root, mode, overlay_text, gateway_doc, base_compose=base_compose) if need_base else None
    if resolved_base is not None:
        base_text = read_regular_text(resolved_base)
        if compose_pg_ports is None and base_text.lstrip().startswith('{'):
            base_ports = {p for _ip, p in _extract_postgres_published_ports(_parse_json_compose(base_text))}
            if base_ports:
                compose_pg_ports = base_ports
        sources['__base_compose__'] = {
            'path': str(resolved_base.resolve()),
            'sha256': hashlib.sha256(base_text.encode('utf-8')).hexdigest(),
        }
        for svc, key, value, is_raw in _compose_layer_items(
            base_text,
            allow_base_defaults=True,
            root=root,
            resolve_env_files=True,
            sources=sources,
            base_dir=resolved_base.parent,
        ):
            effective_services.setdefault(svc, {})[key] = (value, is_raw)
    for svc, key, value, is_raw in overlay_envs:
        effective_services.setdefault(svc, {})[key] = (value, is_raw)
    for svc, key, value, is_raw in gateway_envs:
        effective_services.setdefault(svc, {})[key] = (value, is_raw)

    overridden_services = {svc for svc, *_ in overlay_envs} | {svc for svc, *_ in gateway_envs}
    for svc, svc_env in effective_services.items():
        if svc == 'mega2-snowflake-cutover' and svc not in overridden_services and 'mega2' in effective_services:
            continue
        for key, (value, is_raw) in svc_env.items():
            if key not in SERVICE_KEYS:
                continue
            if not is_raw:
                if re.search(r'\$(?!\$)', checked(value).replace('$$', '')):
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                value = value.replace('$$', '$')
                file_ref = re.fullmatch(r'\$\{file:/run/secrets/(rustfs-secret|admin-token)\}', value)
                if file_ref and svc in ('mega2', 'mega2-snowflake-cutover'):
                    sec_name = file_ref.group(1)
                    priv_map = gateway_doc.get('x-mega2-private') if isinstance(gateway_doc, dict) else None
                    if not (isinstance(priv_map, dict) and isinstance(priv_map.get(sec_name), str)):
                        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                    if sec_name in ignored:
                        continue
                    sec_path = root / sec_name
                    if not (sec_path.exists() or sec_path.is_symlink()):
                        raise Refusal('LEGACY_CREDENTIAL_MISSING')
                    value = read_private(sec_path).removesuffix('\n')
            if key in DB_KEYS:
                expected_db = EXPECTED_DB_BY_SERVICE_KEY.get((svc, key))
                if expected_db is None:
                    raise Refusal('CREDENTIAL_CONFLICT')
                uri_val = urlsplit(checked(value))
                pw = unquote(uri_val.password or '', errors='strict')
                exp_ports = {5432} if (address is None and uri_val.hostname == 'postgres') else None
                if not local_dsn_matches(value, pw, address=address, database=expected_db, expected_ports=exp_ports):
                    raise Refusal('CREDENTIAL_CONFLICT')
                if compose_pg_ports and uri_val.hostname != 'postgres':
                    if not local_dsn_matches(value, pw, database=expected_db, expected_ports=compose_pg_ports):
                        raise Refusal('CREDENTIAL_CONFLICT')
                add(PG, pw)
            elif key in aliases:
                add(aliases[key], value)

    if ACCESS not in result:
        entry_access = _gateway_entrypoint_access_id(gateway_doc)
        if entry_access:
            add(ACCESS, entry_access)
    return result, sources


def legacy_values(root, *, mode=None, base_compose=None, ignore_files=None, address=None):
    values, _sources = _legacy_read_with_sources(
        root, mode=mode, base_compose=base_compose, ignore_files=ignore_files, address=address
    )
    return values


def _model_web_secrets(model):
    if not isinstance(model, dict):
        return {}
    source = ((model.get('services') or {}).get('megaui-next') or {}).get('environment') or {}
    if not isinstance(source, dict):
        return {}
    out = {}
    for key, option in WEB_SECRETS.items():
        raw = source.get(key)
        if isinstance(raw, str) and raw:
            out[option] = checked(raw.replace('$$', '$'))
    return out


def _compose_references_retired_envs(compose_path, retire_names):
    compose_path = Path(compose_path)
    if compose_path.is_symlink():
        raise Refusal('UNSAFE_CREDENTIAL_FILE')
    if not retire_names:
        return False
    raw = read_regular_text(compose_path)
    target_files = {f'{name}.env' for name in retire_names}
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError:
        doc = None
    if isinstance(doc, dict) and isinstance(doc.get('services'), dict):
        for svc_spec in doc['services'].values():
            if not isinstance(svc_spec, dict):
                continue
            env_files = svc_spec.get('env_file')
            items = env_files if isinstance(env_files, list) else ([env_files] if env_files is not None else [])
            for entry in items:
                path_val = entry.get('path') if isinstance(entry, dict) else (entry if isinstance(entry, str) else None)
                if isinstance(path_val, str) and Path(path_val.replace('$$', '$')).name in target_files:
                    return True
        return False
    pattern = re.compile(
        r'(?:^|[/\s:"\'])(' + '|'.join(re.escape(name) for name in sorted(retire_names)) + r')\.env(?:$|\s|["\'])'
    )
    return bool(pattern.search(raw))


def _extract_json_env_dict(env_spec):
    if env_spec is None:
        return {}
    if isinstance(env_spec, dict):
        out = {}
        for k, v in env_spec.items():
            if not isinstance(k, str):
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            out[k] = v
        return out
    if isinstance(env_spec, list):
        out = {}
        for entry in env_spec:
            if not isinstance(entry, str) or '=' not in entry:
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            k, v = entry.split('=', 1)
            out[k] = v
        return out
    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')


def _collect_regen_prior_web_secrets(root):
    prior_web = {}

    def _record(opt_k, raw_val):
        val = checked(raw_val)
        if prior_web.setdefault(opt_k, val) != val:
            raise Refusal('CREDENTIAL_CONFLICT')

    for env_name in ('megaui-next.env', 'website-next.env'):
        env_path = root / env_name
        if os.path.lexists(env_path):
            for env_k, opt_k in WEB_SECRETS.items():
                raw_val = read_env(env_path).get(env_k)
                if raw_val is not None:
                    _record(opt_k, raw_val)

    for src_name in ('deploy-local.compose.yml', 'gateway.json'):
        src_path = root / src_name
        if not os.path.lexists(src_path):
            continue
        if src_path.is_symlink():
            raise Refusal('UNSAFE_CREDENTIAL_FILE')
        src_text = read_regular_text(src_path) if src_name == 'deploy-local.compose.yml' else read_private(src_path)
        for _svc, key, value, is_raw in _compose_layer_items(
            src_text, allow_base_defaults=False, root=root, resolve_env_files=True
        ):
            if key not in WEB_SECRETS:
                continue
            if not is_raw:
                if re.search(r'\$(?!\$)', checked(value).replace('$$', '')):
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                value = value.replace('$$', '$')
            _record(WEB_SECRETS[key], value)
    return prior_web


_SVC_IMAGE_OPTIONS = {
    'postgres': 'images.postgres',
    'redis': 'images.redis',
    'rustfs': 'images.rustfs',
    'rustfs-init': 'images.rustfs_init',
    'mega2': 'images.mega2',
    'megaui-next': 'images.megaui_next',
    'megaui-collab': 'images.megaui_collab',
    'website-db-init': 'images.website_db_init',
    'nginx': 'images.nginx',
}
_SVC_BIND_OPTIONS = {
    ('postgres', '/var/lib/postgresql'): 'paths.postgres_dir',
    ('rustfs', '/data'): 'paths.rustfs_dir',
    ('redis', '/data'): 'paths.redis_dir',
    ('mega2', '/var/lib/mega2'): 'paths.mega2_data_dir',
}


def _normalize_mount_spec(mount):
    if isinstance(mount, dict):
        tgt = mount.get('target')
        if not isinstance(tgt, str) or not tgt:
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
        norm_tgt = tgt.rstrip('/') or '/'
        norm = {
            'type': mount.get('type') or 'volume',
            'source': mount.get('source'),
            'target': norm_tgt,
            'read_only': bool(mount.get('read_only', False)),
        }
        for extra_k in ('consistency', 'tmpfs', 'volume', 'bind'):
            val = mount.get(extra_k)
            if extra_k == 'bind' and isinstance(val, dict):
                cleaned = {bk: bv for bk, bv in val.items() if not (bk == 'create_host_path' and bv is True)}
                if cleaned:
                    norm[extra_k] = cleaned
            elif val not in (None, {}):
                norm[extra_k] = val
        extra_keys = set(mount) - {'type', 'source', 'target', 'read_only', 'consistency', 'tmpfs', 'volume', 'bind'}
        for ek in sorted(extra_keys):
            if mount[ek] is not None:
                norm[ek] = mount[ek]
        return norm_tgt, norm
    if isinstance(mount, str) and mount:
        if ':' in mount:
            parts = mount.split(':')
            if len(parts) == 2:
                src, tgt = parts
                ro = False
            elif len(parts) == 3:
                src, tgt, mode_str = parts
                ro = 'ro' in [tok.strip() for tok in mode_str.split(',') if tok.strip()]
            else:
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            if not tgt:
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            norm_tgt = tgt.rstrip('/') or '/'
            mtype = 'bind' if (src.startswith(('/', '.', '~')) or '/' in src) else 'volume'
            return norm_tgt, {'type': mtype, 'source': src, 'target': norm_tgt, 'read_only': ro}
        norm_tgt = mount.rstrip('/') or '/'
        return norm_tgt, {'type': 'volume', 'source': None, 'target': norm_tgt, 'read_only': False}
    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')


def _mounts_equivalent(m1, m2):
    return m1 == m2


def _collect_service_volume_names(services_dict, *, only_services=None):
    names = set()
    if not isinstance(services_dict, dict):
        return names
    for svc_name, spec in services_dict.items():
        if only_services is not None and svc_name not in only_services:
            continue
        if not isinstance(spec, dict):
            continue
        for mount in spec.get('volumes') or []:
            try:
                _tgt, norm = _normalize_mount_spec(mount)
            except Refusal:
                continue
            if norm.get('type') == 'volume' and isinstance(norm.get('source'), str) and norm['source']:
                names.add(norm['source'])
    return names


def _parse_port_entry(entry):
    if isinstance(entry, dict):
        tgt = entry.get('target')
        pub = entry.get('published')
        proto = str(entry.get('protocol') or 'tcp').lower()
        host_ip = str(entry.get('host_ip') or '')
        try:
            tgt_i = int(tgt) if tgt is not None else None
            pub_i = int(pub) if pub is not None else None
        except (TypeError, ValueError) as exc:
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT') from exc
        return host_ip, pub_i, tgt_i, proto, entry
    if isinstance(entry, str):
        raw, _sep, proto_part = entry.partition('/')
        proto = (proto_part or 'tcp').lower()
        parts = raw.split(':')
        if len(parts) == 3:
            host_ip, pub_s, tgt_s = parts
        elif len(parts) == 2:
            host_ip, pub_s, tgt_s = '', parts[0], parts[1]
        elif len(parts) == 1:
            return '', None, int(parts[0]) if parts[0].isdigit() else None, proto, entry
        else:
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
        try:
            pub_i = int(pub_s) if pub_s else None
            tgt_i = int(tgt_s)
        except ValueError as exc:
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT') from exc
        return host_ip, pub_i, tgt_i, proto, entry
    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')


def _extract_postgres_published_ports(doc):
    if not isinstance(doc, dict):
        return []
    pg_spec = (doc.get('services') or {}).get('postgres')
    if not isinstance(pg_spec, dict):
        return []
    ports = pg_spec.get('ports')
    if not ports:
        return []
    if not isinstance(ports, list):
        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
    found = []
    for entry in ports:
        host_ip, pub_i, tgt_i, proto, _raw = _parse_port_entry(entry)
        if tgt_i == 5432 and proto == 'tcp' and pub_i is not None:
            found.append((host_ip, pub_i))
    return found


def _set_postgres_published_port(doc, target_port):
    if not isinstance(doc, dict):
        return
    pg_spec = (doc.get('services') or {}).get('postgres')
    if not isinstance(pg_spec, dict) or not pg_spec.get('ports'):
        return
    ports = pg_spec['ports']
    if not isinstance(ports, list):
        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
    new_ports = []
    updated = 0
    for entry in ports:
        host_ip, pub_i, tgt_i, proto, raw = _parse_port_entry(entry)
        if tgt_i == 5432 and proto == 'tcp' and pub_i is not None:
            updated += 1
            if isinstance(raw, dict):
                item = copy.deepcopy(raw)
                item['published'] = str(target_port) if isinstance(raw.get('published'), str) else int(target_port)
                new_ports.append(item)
            else:
                prefix = f'{host_ip}:' if host_ip else ''
                suffix = f'/{proto}' if '/' in str(raw) else ''
                new_ports.append(f'{prefix}{target_port}:5432{suffix}')
        else:
            new_ports.append(copy.deepcopy(raw))
    if updated > 1:
        raise Refusal('CREDENTIAL_CONFLICT')
    pg_spec['ports'] = new_ports


def _uses_host_network_pg(doc):
    if not isinstance(doc, dict):
        return False
    svcs = doc.get('services') or {}
    if not isinstance(svcs, dict):
        return False
    return any(
        isinstance(svcs.get(name), dict) and svcs[name].get('network_mode') == 'host'
        for name in ('mega2', 'megaui-next', 'website-db-init')
    )


def _validate_effective_compose_pg_dsn(compose_doc, env):
    if not isinstance(compose_doc, dict):
        return
    svcs = compose_doc.get('services') or {}
    pg_ports = _extract_postgres_published_ports(compose_doc)
    if not pg_ports:
        return
    unique_pub_ports = sorted({pub for _ip, pub in pg_ports})
    for svc_name, pairs in (env or {}).items():
        svc_spec = svcs.get(svc_name) if isinstance(svcs, dict) else None
        is_host_net = isinstance(svc_spec, dict) and svc_spec.get('network_mode') == 'host'
        for key, dsn in (pairs or {}).items():
            if key not in DB_KEYS:
                continue
            parsed = urlsplit(checked(dsn))
            host = (parsed.hostname or '').lower()
            port = _dsn_port(parsed)
            is_loopback = host in ('127.0.0.1', 'localhost')
            if is_host_net:
                if not is_loopback or len(unique_pub_ports) != 1 or port != unique_pub_ports[0]:
                    raise Refusal('CREDENTIAL_CONFLICT')
            elif is_loopback:
                if len(unique_pub_ports) != 1 or port != unique_pub_ports[0]:
                    raise Refusal('CREDENTIAL_CONFLICT')


def _extract_yaml_service_images(text):
    images = {}
    services_indent = None
    svc_indent = None
    prop_indent = None
    current_svc = ''
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        depth = len(line) - len(line.lstrip())
        clean = _strip_yaml_comment(line).strip()
        if not clean:
            continue
        if svc_indent is not None and depth <= svc_indent:
            prop_indent = None
            svc_indent = None
            current_svc = ''
        if services_indent is not None and depth <= services_indent:
            prop_indent = None
            services_indent = None
        if services_indent is None:
            if ':' in clean and not clean.startswith('- '):
                raw_top, rest_top = clean.split(':', 1)
                if _unquote_yaml_key(raw_top) == 'services' and not rest_top.strip():
                    services_indent = depth
        elif svc_indent is None:
            if clean.endswith(':') and not clean.startswith('- '):
                svc_indent = depth
                prop_indent = None
                raw_svc = _unquote_yaml_key(clean[:-1])
                current_svc = 'megaui-next' if raw_svc == 'website-next' else raw_svc
        else:
            if prop_indent is None:
                prop_indent = depth
            if depth > prop_indent or ':' not in clean or clean.startswith('- '):
                continue
            raw_prop, rest_prop = clean.split(':', 1)
            if _unquote_yaml_key(raw_prop) == 'image':
                rest = rest_prop.strip()
                if not rest:
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                val = _parse_yaml_scalar(rest, allow_base_defaults=False)
                if not isinstance(val, str) or not val:
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                images[current_svc] = val
    return images


_AMBIGUOUS_YAML_ENTRYPOINT = object()


def _yaml_entrypoint_has_unescaped_dollar(value):
    if isinstance(value, str):
        return '$' in value.replace('$$', '')
    if isinstance(value, list):
        return any(_yaml_entrypoint_has_unescaped_dollar(item) for item in value)
    return False


def _extract_yaml_rustfs_init_entrypoint(text):
    """Extract services.rustfs-init.entrypoint from plain YAML when unambiguous."""
    services_indent = None
    svc_indent = None
    prop_indent = None
    current_svc = ''
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        idx += 1
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        depth = len(line) - len(line.lstrip())
        clean = _strip_yaml_comment(line).strip()
        if not clean:
            continue
        if svc_indent is not None and depth <= svc_indent:
            prop_indent = None
            svc_indent = None
            current_svc = ''
        if services_indent is not None and depth <= services_indent:
            prop_indent = None
            services_indent = None
        if services_indent is None:
            if ':' in clean and not clean.startswith('- '):
                raw_top, rest_top = clean.split(':', 1)
                if _unquote_yaml_key(raw_top) == 'services' and not rest_top.strip():
                    services_indent = depth
        elif svc_indent is None:
            if clean.endswith(':') and not clean.startswith('- '):
                svc_indent = depth
                prop_indent = None
                current_svc = _unquote_yaml_key(clean[:-1])
        else:
            if prop_indent is None:
                prop_indent = depth
            if depth > prop_indent or ':' not in clean or clean.startswith('- '):
                continue
            raw_prop, rest_prop = clean.split(':', 1)
            if current_svc != 'rustfs-init' or _unquote_yaml_key(raw_prop) != 'entrypoint':
                continue
            rest = rest_prop.strip()
            if rest in ('null', '~'):
                return True, None
            if rest and rest[0] in ('>', '|'):
                style = rest[0]
                if rest[1:].strip('+-0123456789'):
                    return True, _AMBIGUOUS_YAML_ENTRYPOINT
                block = []
                block_indent = None
                while idx < len(lines):
                    bline = lines[idx]
                    if not bline.strip():
                        if block_indent is not None:
                            block.append('')
                        idx += 1
                        continue
                    bdepth = len(bline) - len(bline.lstrip())
                    if bdepth <= prop_indent:
                        break
                    if block_indent is None:
                        block_indent = bdepth
                    block.append(bline[block_indent:] if len(bline) >= block_indent else bline.lstrip())
                    idx += 1
                joined = (' '.join(part.strip() for part in block if part.strip())
                          if style == '>' else '\n'.join(block).strip())
                if _yaml_entrypoint_has_unescaped_dollar(joined):
                    return True, _AMBIGUOUS_YAML_ENTRYPOINT
                return True, joined
            if not rest:
                items = []
                while idx < len(lines):
                    sline = lines[idx]
                    if not sline.strip() or sline.lstrip().startswith('#'):
                        idx += 1
                        continue
                    sdepth = len(sline) - len(sline.lstrip())
                    if sdepth <= prop_indent:
                        break
                    sclean = _strip_yaml_comment(sline).strip()
                    if not sclean.startswith('- '):
                        return True, _AMBIGUOUS_YAML_ENTRYPOINT
                    try:
                        items.append(_parse_yaml_scalar(sclean[2:].strip(), allow_base_defaults=False))
                    except Refusal:
                        return True, _AMBIGUOUS_YAML_ENTRYPOINT
                    idx += 1
                if not items:
                    return True, None
                if _yaml_entrypoint_has_unescaped_dollar(items):
                    return True, _AMBIGUOUS_YAML_ENTRYPOINT
                return True, items
            if rest.startswith('['):
                try:
                    parsed = json.loads(rest)
                except json.JSONDecodeError:
                    return True, _AMBIGUOUS_YAML_ENTRYPOINT
                if _yaml_entrypoint_has_unescaped_dollar(parsed):
                    return True, _AMBIGUOUS_YAML_ENTRYPOINT
                return True, parsed
            try:
                scalar_val = _parse_yaml_scalar(rest, allow_base_defaults=False)
            except Refusal:
                return True, _AMBIGUOUS_YAML_ENTRYPOINT
            if _yaml_entrypoint_has_unescaped_dollar(scalar_val):
                return True, _AMBIGUOUS_YAML_ENTRYPOINT
            return True, scalar_val
    return False, None


def _merge_prior_compose_overrides(root, model, retire, *, explicit_options=None, values=None, explicit_pg_port=None, prior_model=None):
    root = Path(root)
    retire_set = set(retire or ())
    effective_model = copy.deepcopy(model)
    dst_services = effective_model.setdefault('services', {})
    prior_services = (prior_model.get('services') or {}) if isinstance(prior_model, dict) else {}
    prior_volumes = (prior_model.get('volumes') or {}) if isinstance(prior_model, dict) else {}

    def _prior_service_spec(svc_name, norm_svc):
        if not isinstance(prior_services, dict):
            return None
        spec = prior_services.get(svc_name)
        if spec is None and norm_svc != svc_name:
            spec = prior_services.get(norm_svc)
        if spec is None and norm_svc == 'megaui-next':
            spec = prior_services.get('website-next')
        return spec if isinstance(spec, dict) else None

    gw_nonsecret = {}
    gw_path = root / 'gateway.json'
    if os.path.lexists(gw_path):
        if gw_path.is_symlink():
            raise Refusal('UNSAFE_CREDENTIAL_FILE')
        gw_text = read_private(gw_path)
        if gw_text.lstrip().startswith('{'):
            gw_doc = _parse_json_compose(gw_text)
            for svc_name, spec in (gw_doc.get('services') or {}).items():
                if not isinstance(spec, dict):
                    continue
                norm_svc = 'megaui-next' if svc_name == 'website-next' else svc_name
                if norm_svc in retire_set:
                    continue
                gw_env = _extract_json_env_dict(spec.get('environment'))
                for ek, ev in gw_env.items():
                    if ek in SERVICE_KEYS:
                        continue
                    if gw_nonsecret.setdefault(norm_svc, {}).setdefault(ek, ev) != ev:
                        raise Refusal('CREDENTIAL_CONFLICT')

    prev_compose = root / 'deploy-local.compose.yml'
    if not os.path.lexists(prev_compose):
        return effective_model
    if prev_compose.is_symlink():
        raise Refusal('UNSAFE_CREDENTIAL_FILE')
    prev_text = read_regular_text(prev_compose)

    seen_nonsecret = {}
    managed_paths = {_canonical_file_path(root / f'{s}.env') for s in MANAGED_ENV_SERVICES}

    def _record_nonsecret(norm_svc, ek, ev):
        if ek in SERVICE_KEYS:
            return
        if seen_nonsecret.setdefault(norm_svc, {}).setdefault(ek, ev) != ev:
            raise Refusal('CREDENTIAL_CONFLICT')
        if ek in gw_nonsecret.get(norm_svc, {}) and gw_nonsecret[norm_svc][ek] != ev:
            raise Refusal('CREDENTIAL_CONFLICT')

    def _collect_non_managed_env_files(ef_list, norm_svc):
        non_managed = _filter_non_managed_env_files(ef_list, root, managed_paths)
        if non_managed:
            for _cand_path, _req, pairs, _fmt in _resolve_env_file_specs(
                non_managed, root=root, norm_svc=norm_svc
            ):
                for ek, ev in pairs.items():
                    _record_nonsecret(norm_svc, ek, ev.replace('$', '$$'))

    if prev_text.lstrip().startswith('{'):
        prev_doc = _parse_json_compose(prev_text)
        prev_services = prev_doc.get('services') or {}
        if not isinstance(prev_services, dict):
            raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
        retired_svc_keys = {
            sn for sn in prev_services
            if ('megaui-next' if sn == 'website-next' else sn) in retire_set
        }
        kept_svc_keys = set(prev_services) - retired_svc_keys
        retired_vol_refs = _collect_service_volume_names(prev_services, only_services=retired_svc_keys)
        kept_vol_refs = _collect_service_volume_names(prev_services, only_services=kept_svc_keys)
        for top_k, top_v in prev_doc.items():
            if top_k in ('services', 'volumes', 'name'):
                continue
            if isinstance(prior_model, dict) and top_k in prior_model and prior_model[top_k] == top_v:
                continue
            if top_k not in effective_model:
                effective_model[top_k] = copy.deepcopy(top_v)
            elif effective_model[top_k] != top_v:
                raise Refusal('CREDENTIAL_CONFLICT')

        for svc_name, prev_spec in prev_services.items():
            if not isinstance(prev_spec, dict) or 'extends' in prev_spec:
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            norm_svc = 'megaui-next' if svc_name == 'website-next' else svc_name
            if norm_svc in retire_set:
                continue
            prior_spec = _prior_service_spec(svc_name, norm_svc)
            prev_env = _extract_json_env_dict(prev_spec.get('environment'))
            ef_val = prev_spec.get('env_file')
            if ef_val is not None:
                ef_list = [ef_val] if isinstance(ef_val, str) else ef_val
                if not isinstance(ef_list, list):
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                _collect_non_managed_env_files(ef_list, norm_svc)
            for ek, ev in prev_env.items():
                _record_nonsecret(norm_svc, ek, ev)

            if norm_svc not in dst_services:
                svc_copy = copy.deepcopy(prev_spec)
                svc_copy.pop('env_file', None)
                clean_env = {ek: ev for ek, ev in prev_env.items() if ek not in SERVICE_KEYS}
                if seen_nonsecret.get(norm_svc):
                    clean_env.update(seen_nonsecret[norm_svc])
                if clean_env:
                    svc_copy['environment'] = clean_env
                else:
                    svc_copy.pop('environment', None)
                dst_services[norm_svc] = svc_copy
                continue

            dst_spec = dst_services[norm_svc]
            if 'image' in prev_spec:
                prev_img = prev_spec['image']
                if not isinstance(prev_img, str) or not prev_img:
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                img_opt = _SVC_IMAGE_OPTIONS.get(norm_svc)
                img_overridden = bool(explicit_options and (img_opt in explicit_options or 'images.tag' in explicit_options))
                is_prior_default_img = bool(prior_spec is not None and 'image' in prior_spec and prev_img == prior_spec['image'])
                if not img_overridden:
                    if not is_prior_default_img:
                        dst_spec['image'] = prev_img
                elif img_opt in (explicit_options or ()) and (values or {}).get(img_opt):
                    wanted_img = values[img_opt]
                    if dst_spec.get('image') != wanted_img:
                        if prev_img == wanted_img:
                            dst_spec['image'] = prev_img
                        else:
                            raise Refusal('CREDENTIAL_CONFLICT')

            if 'volumes' in prev_spec and prev_spec['volumes'] is not None:
                prev_mounts = prev_spec['volumes']
                if not isinstance(prev_mounts, list):
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                prior_by_tgt = {}
                if prior_spec is not None and isinstance(prior_spec.get('volumes'), list):
                    for prm in prior_spec['volumes']:
                        try:
                            pr_tgt, pr_norm = _normalize_mount_spec(prm)
                        except Refusal:
                            continue
                        prior_by_tgt[pr_tgt] = pr_norm
                dst_mounts = list(dst_spec.get('volumes') or [])
                dst_by_tgt = {}
                for dm in dst_mounts:
                    dtgt, dnorm = _normalize_mount_spec(dm)
                    if dtgt in dst_by_tgt:
                        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                    dst_by_tgt[dtgt] = (dm, dnorm)
                for pm in prev_mounts:
                    ptgt, pnorm = _normalize_mount_spec(pm)
                    is_prior_default_mount = ptgt in prior_by_tgt and _mounts_equivalent(pnorm, prior_by_tgt[ptgt])
                    if ptgt not in dst_by_tgt:
                        if not is_prior_default_mount:
                            dst_mounts.append(copy.deepcopy(pm))
                            dst_by_tgt[ptgt] = (pm, pnorm)
                    else:
                        _dm, dnorm = dst_by_tgt[ptgt]
                        if not _mounts_equivalent(pnorm, dnorm):
                            bind_opt = _SVC_BIND_OPTIONS.get((norm_svc, ptgt))
                            bind_overridden = bool(
                                bind_opt and explicit_options
                                and (bind_opt in explicit_options or ('paths.data_dir' in explicit_options and (values or {}).get(bind_opt)))
                            )
                            if not bind_overridden and not is_prior_default_mount:
                                raise Refusal('CREDENTIAL_CONFLICT')
                if dst_mounts:
                    dst_spec['volumes'] = dst_mounts

            for prop_k, prop_v in prev_spec.items():
                if prop_k in ('environment', 'env_file', 'image', 'volumes'):
                    continue
                if prop_k == 'entrypoint' and norm_svc == 'rustfs-init':
                    continue
                if prop_k == 'ports' and norm_svc == 'postgres' and explicit_pg_port is not None:
                    prev_tmp = {'services': {'postgres': {'ports': copy.deepcopy(prop_v)}}}
                    if _extract_postgres_published_ports(prev_tmp):
                        _set_postgres_published_port(prev_tmp, explicit_pg_port)
                        adj_prev_ports = prev_tmp['services']['postgres']['ports']
                        if 'ports' not in dst_spec:
                            dst_spec['ports'] = adj_prev_ports
                        else:
                            dst_tmp = {'services': {'postgres': {'ports': copy.deepcopy(dst_spec['ports'])}}}
                            if _extract_postgres_published_ports(dst_tmp):
                                _set_postgres_published_port(dst_tmp, explicit_pg_port)
                                dst_spec['ports'] = dst_tmp['services']['postgres']['ports']
                            norm_prev_ports = [_parse_port_entry(p)[:4] for p in adj_prev_ports]
                            norm_dst_ports = [_parse_port_entry(p)[:4] for p in (dst_spec.get('ports') or [])]
                            if norm_prev_ports != norm_dst_ports:
                                raise Refusal('CREDENTIAL_CONFLICT')
                        continue
                if prop_k == 'labels':
                    prior_labels = (prior_spec.get('labels') if (prior_spec is not None and isinstance(prior_spec.get('labels'), dict)) else {})
                    if 'labels' not in dst_spec:
                        if prior_spec is not None and 'labels' in prior_spec and prior_spec['labels'] == prop_v:
                            continue
                        if isinstance(prop_v, dict) and prior_labels:
                            kept_labels = {lk: copy.deepcopy(lv) for lk, lv in prop_v.items() if lk != 'com.mega2.project' and not (lk in prior_labels and prior_labels[lk] == lv)}
                            if kept_labels:
                                dst_spec['labels'] = kept_labels
                        else:
                            dst_spec['labels'] = copy.deepcopy(prop_v)
                    elif isinstance(dst_spec['labels'], dict) and isinstance(prop_v, dict):
                        for lk, lv in prop_v.items():
                            if lk == 'com.mega2.project':
                                continue
                            if lk in prior_labels and prior_labels[lk] == lv:
                                continue
                            if lk not in dst_spec['labels']:
                                dst_spec['labels'][lk] = copy.deepcopy(lv)
                            elif dst_spec['labels'][lk] != lv:
                                raise Refusal('CREDENTIAL_CONFLICT')
                    elif prior_spec is not None and 'labels' in prior_spec and prior_spec['labels'] == prop_v:
                        continue
                    elif dst_spec['labels'] != prop_v:
                        raise Refusal('CREDENTIAL_CONFLICT')
                    continue
                if prior_spec is not None and prop_k in prior_spec and prior_spec[prop_k] == prop_v:
                    continue
                if prop_k not in dst_spec:
                    dst_spec[prop_k] = copy.deepcopy(prop_v)
                elif dst_spec[prop_k] != prop_v:
                    raise Refusal('CREDENTIAL_CONFLICT')

        if 'volumes' in prev_doc and prev_doc['volumes'] is not None:
            if not isinstance(prev_doc['volumes'], dict):
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            raw_dst_vols = effective_model.get('volumes')
            if raw_dst_vols is None:
                dst_vols = {}
            elif not isinstance(raw_dst_vols, dict):
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            else:
                dst_vols = copy.deepcopy(raw_dst_vols)
            merged_vol_refs = _collect_service_volume_names(dst_services)
            for vname, vspec in prev_doc['volumes'].items():
                if (vname in retired_vol_refs and vname not in kept_vol_refs
                        and vname not in merged_vol_refs and vname not in dst_vols):
                    continue
                norm_prev_v = {} if vspec is None else vspec
                is_prior_default_vol = (
                    vname in prior_volumes
                    and ({} if prior_volumes[vname] is None else prior_volumes[vname]) == norm_prev_v
                )
                if vname not in dst_vols:
                    if not (is_prior_default_vol and vname not in merged_vol_refs):
                        dst_vols[vname] = copy.deepcopy(vspec)
                else:
                    norm_dst_v = {} if dst_vols[vname] is None else dst_vols[vname]
                    if norm_dst_v != norm_prev_v:
                        if norm_dst_v == {}:
                            dst_vols[vname] = copy.deepcopy(vspec)
                        elif norm_prev_v != {} and not is_prior_default_vol:
                            raise Refusal('CREDENTIAL_CONFLICT')
            if dst_vols:
                effective_model['volumes'] = dst_vols
    else:
        declared_svcs, env_files_by_svc, env_vars_by_svc = _parse_compose_layers(
            prev_text,
            allow_base_defaults=False,
            include_nonsecret_env=True,
            reject_unpreserved_yaml=True,
            retire_services=retire_set,
        )
        yaml_images = _extract_yaml_service_images(prev_text)
        for norm_svc, prev_img in yaml_images.items():
            if norm_svc in retire_set or norm_svc not in dst_services:
                continue
            prior_spec = _prior_service_spec(norm_svc, norm_svc)
            img_opt = _SVC_IMAGE_OPTIONS.get(norm_svc)
            img_overridden = bool(explicit_options and (img_opt in explicit_options or 'images.tag' in explicit_options))
            is_prior_default_img = bool(prior_spec is not None and 'image' in prior_spec and prev_img == prior_spec['image'])
            if not img_overridden:
                if not is_prior_default_img:
                    dst_services[norm_svc]['image'] = prev_img
            elif img_opt in (explicit_options or ()) and (values or {}).get(img_opt):
                wanted_img = values[img_opt]
                if dst_services[norm_svc].get('image') != wanted_img:
                    if prev_img == wanted_img:
                        dst_services[norm_svc]['image'] = prev_img
                    else:
                        raise Refusal('CREDENTIAL_CONFLICT')
        for norm_svc in declared_svcs:
            if norm_svc in retire_set:
                continue
            ef_list = env_files_by_svc.get(norm_svc) or []
            if ef_list:
                _collect_non_managed_env_files(ef_list, norm_svc)
            for ek, ev in env_vars_by_svc.get(norm_svc, ()):
                _record_nonsecret(norm_svc, ek, ev)

    for norm_svc, prev_vars in seen_nonsecret.items():
        if norm_svc in retire_set or norm_svc not in dst_services:
            continue
        prior_spec = _prior_service_spec(norm_svc, norm_svc)
        prior_env = _extract_json_env_dict(prior_spec.get('environment')) if prior_spec is not None else {}
        dst_spec = dst_services[norm_svc]
        dst_env = _extract_json_env_dict(dst_spec.get('environment'))
        # Compare a saved OCI override with the explicit CLI setting.
        if norm_svc == 'mega2' and 'MEGA_OCI__ENABLED' in prev_vars and 'oci.enabled' in (explicit_options or ()):
            dst_env['MEGA_OCI__ENABLED'] = 'true' if values['oci.enabled'] else 'false'
        for ek, ev in prev_vars.items():
            if prior_spec is not None and ek in prior_env and str(prior_env[ek]) == str(ev):
                continue
            if ek not in dst_env or dst_env[ek] in (None, ''):
                dst_env[ek] = ev
            elif str(dst_env[ek]) != str(ev):
                raise Refusal('CREDENTIAL_CONFLICT')
        dst_spec['environment'] = dst_env

    return effective_model


def _collect_regen_prior_nonsecret_envs(root, active_services, *, model=None):
    root = Path(root)
    preserved = {}
    managed_paths = {_canonical_file_path(root / f'{s}.env') for s in MANAGED_ENV_SERVICES}

    def _record(svc_name, ek, raw_val):
        val = checked(raw_val)
        svc_map = preserved.setdefault(svc_name, {})
        if ek in svc_map and svc_map[ek] != val:
            raise Refusal('CREDENTIAL_CONFLICT')
        svc_map[ek] = val

    for svc in sorted(active_services):
        stems = [svc] + (['website-next'] if svc == 'megaui-next' else [])
        for stem in stems:
            env_path = root / f'{stem}.env'
            if os.path.lexists(env_path):
                for ek, raw_val in read_env(env_path).items():
                    if ek in SERVICE_KEYS:
                        continue
                    _record(svc, ek, raw_val)

    if not preserved:
        return {}

    def _unescape_and_check(svc_name, ek, value, *, is_raw=False):
        if svc_name not in preserved or ek not in preserved[svc_name]:
            return
        val = checked(value)
        if not is_raw:
            if re.search(r'\$(?!\$)', val.replace('$$', '')):
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
            val = val.replace('$$', '$')
        if preserved[svc_name][ek] != val:
            raise Refusal('CREDENTIAL_CONFLICT')

    for src_name in ('gateway.json', 'deploy-local.compose.yml'):
        src_path = root / src_name
        if not os.path.lexists(src_path):
            continue
        if src_path.is_symlink():
            raise Refusal('UNSAFE_CREDENTIAL_FILE')
        src_text = read_regular_text(src_path) if src_name == 'deploy-local.compose.yml' else read_private(src_path)
        if src_text.lstrip().startswith('{'):
            doc = _parse_json_compose(src_text)
            for svc_name, spec in (doc.get('services') or {}).items():
                if not isinstance(spec, dict):
                    continue
                if 'extends' in spec:
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                norm_svc = 'megaui-next' if svc_name == 'website-next' else svc_name
                if norm_svc not in preserved:
                    continue
                ef_val = spec.get('env_file')
                if ef_val is not None:
                    ef_list = [ef_val] if isinstance(ef_val, str) else (ef_val if isinstance(ef_val, list) else [])
                    non_managed = _filter_non_managed_env_files(ef_list, root, managed_paths)
                    if non_managed:
                        for _cp, _req, pairs, _fmt in _resolve_env_file_specs(non_managed, root=root, norm_svc=norm_svc):
                            for ek, ev in pairs.items():
                                _unescape_and_check(norm_svc, ek, ev, is_raw=True)
                for ek, ev in _extract_json_env_dict(spec.get('environment')).items():
                    _unescape_and_check(norm_svc, ek, str(ev), is_raw=False)
        else:
            declared_svcs, env_files_by_svc, env_vars_by_svc = _parse_compose_layers(
                src_text, allow_base_defaults=False, include_nonsecret_env=True
            )
            for norm_svc in declared_svcs:
                if norm_svc not in preserved:
                    continue
                ef_list = env_files_by_svc.get(norm_svc) or []
                non_managed = _filter_non_managed_env_files(ef_list, root, managed_paths)
                if non_managed:
                    for _cp, _req, pairs, _fmt in _resolve_env_file_specs(non_managed, root=root, norm_svc=norm_svc):
                        for ek, ev in pairs.items():
                            _unescape_and_check(norm_svc, ek, ev, is_raw=True)
                for ek, ev in env_vars_by_svc.get(norm_svc, ()):
                    _unescape_and_check(norm_svc, ek, ev, is_raw=False)

    if isinstance(model, dict):
        for svc_name, spec in (model.get('services') or {}).items():
            if not isinstance(spec, dict):
                continue
            norm_svc = 'megaui-next' if svc_name == 'website-next' else svc_name
            if norm_svc not in preserved:
                continue
            for ek, ev in _extract_json_env_dict(spec.get('environment')).items():
                if ev is not None:
                    _unescape_and_check(norm_svc, ek, str(ev), is_raw=False)

    return preserved


def adopt(root, probe, mode='storage-only', *, action='keep', empty=False, regenerate=False,
          dry_run=False, explicit_secrets=None, address='postgres:5432', base_compose=None,
          ignore_files=None, model=None, values=None, explicit_options=None, explicit_pg_port=None,
          prior_model=None):
    root = Path(root)
    private_root(root)
    if action not in ('keep', 'wipe', 'create'):
        raise Refusal('INVALID_VOLUME_ACTION')
    if regenerate:
        if empty is not True:
            raise Refusal('ROTATION_REQUIRED')
        clean_gw_text = _sanitize_legacy_gateway_json(root / 'gateway.json', root)
        retire_legacy_files = [
            root / fname
            for fname in LEGACY_RETIRE_KEY_FILES
            if os.path.lexists(root / fname)
        ]
        for rpath in retire_legacy_files:
            _assert_safe_path(rpath)
            read_regular_bytes(rpath)
        push_token_path = root / 'push-token'
        push_token_text = None
        if mode == 'storage-only' and os.path.lexists(push_token_path):
            _assert_safe_path(push_token_path)
            read_private_bytes(push_token_path)
            push_token_text = secrets.token_hex(32) + '\n'
        fresh = {key: secrets.token_hex(32) for key in required(mode)}
        if mode == 'megaui':
            prior_web = _collect_regen_prior_web_secrets(root)
            model_web = _model_web_secrets(model)
            for web_key in WEB_SECRETS.values():
                supplied = (explicit_secrets or {}).get(web_key)
                if supplied is not None:
                    fresh[web_key] = checked(supplied)
                elif web_key in prior_web and web_key in model_web and prior_web[web_key] != model_web[web_key]:
                    raise Refusal('CREDENTIAL_CONFLICT')
                elif web_key in prior_web:
                    fresh[web_key] = checked(prior_web[web_key])
                elif web_key in model_web:
                    fresh[web_key] = checked(model_web[web_key])
        env = service_env(mode, fresh, address)
        prior_nonsecret_envs = _collect_regen_prior_nonsecret_envs(root, set(env), model=model)
        for svc_ns, ns_pairs in prior_nonsecret_envs.items():
            env[svc_ns].update(ns_pairs)
        retire = ((MANAGED_ENV_SERVICES | set(RETIRED_MEGAUI_ALIASES)) - set(env)) if mode == 'storage-only' else ()
        prev_compose = root / 'deploy-local.compose.yml'
        needs_compose_update = False
        prev_doc = None
        prev_text = None
        if os.path.lexists(prev_compose):
            if prev_compose.is_symlink():
                raise Refusal('UNSAFE_CREDENTIAL_FILE')
            prev_text = read_regular_text(prev_compose)
            if prev_text.lstrip().startswith('{'):
                prev_doc = _parse_json_compose(prev_text)
            if retire and _compose_references_retired_envs(prev_compose, retire):
                needs_compose_update = True
            elif _compose_overlay_noncanonical(
                root,
                set(env),
                allow_matching_adopted_inline=False,
                has_complete_marker=False,
                check_gateway=False,
            ):
                needs_compose_update = True
            elif model is not None and (
                set(env) - set(_parse_compose_layers(prev_text, allow_base_defaults=False)[0])
            ):
                needs_compose_update = True
            elif explicit_pg_port is not None:
                if prev_doc is None:
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                prev_pg_ports = _extract_postgres_published_ports(prev_doc)
                if prev_pg_ports:
                    if len(prev_pg_ports) != 1:
                        raise Refusal('CREDENTIAL_CONFLICT')
                    if prev_pg_ports[0][1] != explicit_pg_port:
                        needs_compose_update = True
        if needs_compose_update:
            if model is None:
                raise Refusal('CREDENTIAL_CONFLICT')
            model_svcs = set((model.get('services') or {}).keys())
            if retire and (model_svcs & set(retire)):
                raise Refusal('CREDENTIAL_CONFLICT')
            if mode == 'megaui' and not ({'megaui-next', 'website-next'} & model_svcs):
                raise Refusal('CREDENTIAL_CONFLICT')
            merged_model = _merge_prior_compose_overrides(
                root,
                model,
                retire,
                explicit_options=explicit_options,
                values=values,
                explicit_pg_port=explicit_pg_port,
                prior_model=prior_model,
            )
            if explicit_pg_port is not None and _extract_postgres_published_ports(merged_model):
                _set_postgres_published_port(merged_model, explicit_pg_port)
            if retained_mounts(merged_model, values or {}, strict_config=True) or _external_volume_names(merged_model):
                raise Refusal('ROTATION_REQUIRED')
            if values is not None:
                proj = values.get('deployment.project_name') or root.name
                if inspect_model_storage(proj, merged_model, values):
                    raise Refusal('ROTATION_REQUIRED')
            if (values or {}).get('database.mode') != 'external':
                _validate_effective_compose_pg_dsn(merged_model, env)
            if not dry_run:
                tx_values = dict(values) if isinstance(values, dict) else {'deployment.mode': mode}
                _commit_model_tx(root, merged_model, env, tx_values, publish_all=True, retire=retire, adopted=False,
                                 gateway_text=clean_gw_text, push_token_text=push_token_text,
                                 retire_files=retire_legacy_files, resolve_web=False)
            return env
        if (values or {}).get('database.mode') != 'external' and prev_text is not None:
            if prev_doc is not None:
                _validate_effective_compose_pg_dsn(prev_doc, env)
            elif any(
                (urlsplit(checked(v)).hostname or '').lower() in ('127.0.0.1', 'localhost')
                for svc_vals in env.values() for k, v in svc_vals.items() if k in DB_KEYS
            ) and re.search(r'(?m)^\s*(?:ports|network_mode)\s*:', prev_text):
                raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
        if not dry_run:
            _publish_with_gateway_tx(root, env, retire=retire, adopted=False, gateway_text=clean_gw_text,
                                     push_token_text=push_token_text, retire_files=retire_legacy_files)
        return env
    _validate_live_files(root)
    saved = saved_values(root)
    _validate_saved_dsns(root, saved, address=address)
    model_web = _model_web_secrets(model) if mode == 'megaui' else {}
    if saved and generation_complete(root, mode, address=address, ignore_files=ignore_files):
        for k, v in model_web.items():
            sup = (explicit_secrets or {}).get(k)
            if sup is not None and sup != v:
                raise Refusal('CREDENTIAL_CONFLICT')
        return ensure_project_secrets(root, mode, explicit_secrets, existing=True, dry_run=dry_run, address=address, ignore_files=ignore_files)
    _assert_required_push_token(root, mode, gen_doc=_read_generation(root), ignore_files=ignore_files)
    values, pre_sources = _legacy_read_with_sources(
        root, mode=mode, base_compose=base_compose, ignore_files=ignore_files, address=address
    )
    _validate_saved_dsns(root, saved, password=values.get(PG), address=address)
    for k, v in saved.items():
        if k in values and values[k] != v:
            raise Refusal('CREDENTIAL_CONFLICT')
    for k, v in model_web.items():
        if k in values and values[k] != v:
            raise Refusal('CREDENTIAL_CONFLICT')
        if k in saved and saved[k] != v:
            raise Refusal('CREDENTIAL_CONFLICT')
        sup = (explicit_secrets or {}).get(k)
        if sup is not None and sup != v:
            raise Refusal('CREDENTIAL_CONFLICT')
    if set(required(mode)) - values.keys():
        raise Refusal('LEGACY_CREDENTIAL_MISSING')
    if any(k in values and values[k] != v for k, v in (explicit_secrets or {}).items() if v is not None):
        raise Refusal('ROTATION_REQUIRED')
    if mode == 'megaui' and 'test-account.json' not in (ignore_files or ()):
        ta_path = root / 'test-account.json'
        if ta_path.exists() or ta_path.is_symlink():
            if not all(
                isinstance(values.get('test.' + k), str) and values.get('test.' + k)
                for k in ('username', 'email', 'password', 'http_token')
            ):
                raise Refusal('LEGACY_AUTH_UNPROVEN')
    if probe is None or probe(dict(values), read_only=True) is not True:
        raise Refusal('LEGACY_AUTH_UNPROVEN')
    post_values, post_sources = _legacy_read_with_sources(
        root, mode=mode, base_compose=base_compose, ignore_files=ignore_files, address=address
    )
    if set(pre_sources) - set(post_sources) or set(values) - set(post_values):
        raise Refusal('LEGACY_CREDENTIAL_MISSING')
    if post_sources != pre_sources or post_values != values:
        raise Refusal('CREDENTIAL_CONFLICT')
    adopted_values = dict(values)
    for k, v in (explicit_secrets or {}).items():
        if v is not None and k not in adopted_values and k in WEB_SECRETS.values():
            adopted_values[k] = v
    for k, v in model_web.items():
        if k not in adopted_values:
            adopted_values[k] = v
    return ensure_project_secrets(root, mode, adopted_values, dry_run=dry_run, address=address, adopted=True)


WAL = 'secrets-rotation.pending.json'
EXTERNAL_BIZ_KEYS = (
    'database.external_mega2_url',
    'database.external_megaui_url',
    'database.external_mega2_migrator_url',
    'database.external_migrator_url',
    'database.external_export_url',
    'database.external_views_url',
)
_PG_STORAGE_TLS = threading.local()


def _has_pending_wal(root):
    wal = Path(root) / WAL
    return wal.exists() or wal.is_symlink()


def _normalize_pg_host(host):
    if not isinstance(host, str):
        return ''
    h = host.strip()
    if h.startswith('[') and h.endswith(']'):
        h = h[1:-1]
    return h


def _is_loopback_host(host):
    h = _normalize_pg_host(host).lower()
    if not h or h == 'postgres':
        return False
    if h == 'localhost':
        return True
    try:
        addr = ipaddress.ip_address(h)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    mapped = getattr(addr, 'ipv4_mapped', None)
    return bool(mapped is not None and mapped.is_loopback)


def _is_local_pg_host(host):
    h = _normalize_pg_host(host)
    if not h:
        return False
    if h.lower() == 'postgres':
        return True
    return _is_loopback_host(h)


def _parse_loopback_endpoint(endpoint):
    if not isinstance(endpoint, str) or not endpoint:
        return None
    try:
        host, port = _parse_endpoint_port(endpoint)
    except Refusal:
        return None
    if not _is_loopback_host(host):
        return None
    return host, port


def _endpoint_host(endpoint):
    ep = str(endpoint or '').strip()
    if not ep:
        return ''
    if ep.startswith('['):
        end = ep.find(']')
        if end != -1:
            return ep[1:end].lower()
    return ep.rsplit(':', 1)[0].strip('[]').lower()


def _endpoint_matches(ep1, ep2):
    if ep1 == ep2:
        return True
    if not ep1 or not ep2:
        return False
    h1, s1, p1 = str(ep1).strip().rpartition(':')
    h2, s2, p2 = str(ep2).strip().rpartition(':')
    if not s1 or not s2 or p1 != p2:
        return False
    n1 = _normalize_pg_host(h1)
    n2 = _normalize_pg_host(h2)
    try:
        a1 = ipaddress.ip_address(n1)
        a2 = ipaddress.ip_address(n2)
        a1 = getattr(a1, 'ipv4_mapped', None) or a1
        a2 = getattr(a2, 'ipv4_mapped', None) or a2
        return a1 == a2
    except ValueError:
        return n1.lower() == n2.lower()


def _assert_unambiguous_external_target(root, external):
    if not external:
        return
    ext_host = _endpoint_host(external)
    if _is_local_pg_host(ext_host) and os.path.lexists(Path(root) / 'postgres.env'):
        raise Refusal('CREDENTIAL_CONFLICT')


def _parse_endpoint_port(endpoint):
    if not isinstance(endpoint, str) or not endpoint:
        raise Refusal('INVALID_PG_ADDRESS')
    host, sep, port_str = endpoint.rpartition(':')
    if not sep or not host or not port_str.isdecimal():
        raise Refusal('INVALID_PG_ADDRESS')
    port = int(port_str)
    if not (1 <= port <= 65535):
        raise Refusal('INVALID_PG_ADDRESS')
    return host, port


def _rotation_targets_with_endpoints(root, role, external, *, expected_address=None, mode=None):
    root = Path(root)
    if external:
        _assert_unambiguous_external_target(root, external)
    targets = {}
    local_endpoints = set()
    for service in ('postgres', 'mega2', 'megaui-next', 'megaui-collab', 'website-db-init', 'mega2-migrator'):
        path = root / (service + '.env')
        if not os.path.lexists(path):
            continue
        data = read_env(path)
        for key, value in data.items():
            if key == 'POSTGRES_PASSWORD' and not external and role == 'mega2':
                targets[path.name, key] = value
            elif key in DB_KEYS:
                uri = urlsplit(checked(value))
                try:
                    decoded_user = unquote(uri.username or '', errors='strict')
                except UnicodeDecodeError as exc:
                    raise Refusal('CREDENTIAL_CONFLICT') from exc
                if uri.scheme not in ('postgres', 'postgresql') or not uri.hostname:
                    raise Refusal('INVALID_PG_ADDRESS')
                port = _dsn_port(uri)
                endpoint = f'{uri.hostname}:{port}'
                query_users = [qv for qk, qv in parse_qsl(uri.query, keep_blank_values=True) if qk.lower() == 'user']
                endpoint_matches = (
                    _endpoint_matches(endpoint, external) if external else _is_local_pg_host(uri.hostname)
                )
                if decoded_user == role or role in query_users or endpoint_matches:
                    _reject_dsn_credential_query(uri)
                if decoded_user != role:
                    continue
                if external:
                    if not _endpoint_matches(endpoint, external):
                        continue
                else:
                    if not _is_local_pg_host(uri.hostname):
                        raise Refusal('CREDENTIAL_CONFLICT')
                    expected_db = EXPECTED_DB_BY_SERVICE_KEY.get((service, key))
                    try:
                        parsed_db = unquote(uri.path[1:], errors='strict') if uri.path.startswith('/') else ''
                    except UnicodeDecodeError as exc:
                        raise Refusal('CREDENTIAL_CONFLICT') from exc
                    if expected_db is None or not uri.path.startswith('/') or parsed_db != expected_db:
                        raise Refusal('CREDENTIAL_CONFLICT')
                    local_endpoints.add(endpoint)
                targets[path.name, key] = checked(unquote(uri.password or ''))
    if not external:
        if len(local_endpoints) > 1 or (expected_address and local_endpoints and local_endpoints != {expected_address}):
            raise Refusal('CREDENTIAL_CONFLICT')
        if role == 'mega2':
            required_local = [
                ('postgres.env', 'POSTGRES_PASSWORD'),
                ('mega2.env', 'MEGA_DATABASE__DB_URL'),
            ]
            gen_doc = _read_generation(root)
            gen_files = (
                set(gen_doc.get('files') or [])
                if isinstance(gen_doc, dict) and isinstance(gen_doc.get('files'), list)
                else set()
            )
            megaui_active = (
                mode == 'megaui'
                or any(os.path.lexists(root / f'{svc}.env') for svc in MEGAUI_SERVICES)
                or any(f'{svc}.env' in gen_files for svc in MEGAUI_SERVICES)
            )
            if megaui_active:
                required_local.extend([
                    ('megaui-next.env', 'DATABASE_URL'),
                    ('website-db-init.env', 'DATABASE_URL'),
                    ('website-db-init.env', 'DATABASE_ADMIN_URL'),
                ])
            for req_file, req_key in required_local:
                if (req_file, req_key) not in targets:
                    raise Refusal('ROTATION_TARGET_MISSING')
    if not targets:
        raise Refusal('ROTATION_TARGET_MISSING')
    return targets, local_endpoints


def rotation_targets(root, role, external, *, expected_address=None, mode=None):
    targets, _local_endpoints = _rotation_targets_with_endpoints(
        root, role, external, expected_address=expected_address, mode=mode
    )
    return targets


def _rotated_env_payload(path, targets, new):
    name = path.name
    data = read_env(path)
    for key, value in data.items():
        if (name, key) not in targets:
            continue
        if key == 'POSTGRES_PASSWORD':
            data[key] = new
        else:
            uri = urlsplit(value)
            host = uri.netloc.rsplit('@', 1)[1]
            data[key] = uri._replace(netloc=f'{uri.username}:{new}@{host}').geturl()
    text = ''.join(f'{key}={checked(value)}\n' for key, value in sorted(data.items()))
    if len(text.encode('utf-8')) > MAX_CREDENTIAL_FILE_BYTES:
        raise Refusal('UNSAFE_CREDENTIAL_FILE')
    return path.stem, data, text


def _db_key_targets_rotated_role(key, value, role, external):
    if not isinstance(value, str):
        raise Refusal('CREDENTIAL_CONFLICT')
    raw = checked(value)
    if re.search(r'\$(?!\$)', raw.replace('$$', '')):
        raise Refusal('CREDENTIAL_CONFLICT')
    unescaped = raw.replace('$$', '$')
    try:
        uri = urlsplit(checked(unescaped))
        username = unquote(uri.username or '', errors='strict')
    except (ValueError, UnicodeDecodeError, Refusal) as exc:
        raise Refusal('CREDENTIAL_CONFLICT') from exc
    if uri.scheme not in ('postgres', 'postgresql') or not uri.hostname:
        raise Refusal('CREDENTIAL_CONFLICT')
    try:
        _reject_dsn_credential_query(uri)
    except Refusal as exc:
        raise Refusal('CREDENTIAL_CONFLICT') from exc
    if username != role:
        return False
    endpoint = f'{uri.hostname}:{_dsn_port(uri)}'
    if external:
        return _endpoint_matches(endpoint, external)
    return _is_local_pg_host(uri.hostname)


def _assert_no_inline_rotation_consumers(root, role, external, targets):
    root = Path(root)
    managed_target_paths = {_canonical_file_path(root / fname) for fname, _key in targets}
    target_files = {fn for fn, _ in targets}
    for fname in ('deploy-local.compose.yml', 'gateway.json'):
        path = root / fname
        if not os.path.lexists(path):
            continue
        _assert_safe_path(path)
        text = read_private(path)
        declared_svcs, env_files_by_svc, env_vars_by_svc = _parse_compose_layers(text, allow_base_defaults=False)
        for _svc, items in env_vars_by_svc.items():
            for key, value in items:
                if key == 'POSTGRES_PASSWORD' and not external and role == 'mega2':
                    raise Refusal('CREDENTIAL_CONFLICT')
                if key in DB_KEYS and _db_key_targets_rotated_role(key, value, role, external):
                    raise Refusal('CREDENTIAL_CONFLICT')
        is_minimal_stub = False
        if fname == 'deploy-local.compose.yml' and text.lstrip().startswith('{'):
            raw_doc = _parse_json_compose(text)
            is_minimal_stub = bool(raw_doc.get('services')) and all(v == {} for v in raw_doc['services'].values())
        for svc in declared_svcs:
            expected_fn = f'{svc}.env'
            expected_canon = _canonical_file_path(root / expected_fn)
            raw_spec = env_files_by_svc.get(svc)
            specs = _resolve_env_file_specs(raw_spec, root=root, norm_svc=svc) if raw_spec is not None else []
            for cand_abs, _req, pairs, _fmt in specs:
                cand_canon = _canonical_file_path(cand_abs)
                if cand_canon in managed_target_paths:
                    if cand_canon != expected_canon:
                        raise Refusal('CREDENTIAL_CONFLICT')
                    continue
                for key, value in pairs.items():
                    if key == 'POSTGRES_PASSWORD' and not external and role == 'mega2':
                        raise Refusal('CREDENTIAL_CONFLICT')
                    if key in DB_KEYS and _db_key_targets_rotated_role(key, value, role, external):
                        raise Refusal('CREDENTIAL_CONFLICT')
            if fname == 'deploy-local.compose.yml' and not is_minimal_stub and expected_fn in target_files:
                required_keys = {k for fn, k in targets if fn == expected_fn}
                matched = any(
                    _canonical_file_path(cand_abs) == expected_canon and req is True and all(k in pairs for k in required_keys)
                    for cand_abs, req, pairs, _fmt in specs
                )
                unrelated_ext_override = (
                    external
                    and not any(env_files_by_svc.values())
                    and any(k in DB_KEYS for k, _v in env_vars_by_svc.get(svc, ()))
                )
                if not matched and not unrelated_ext_override:
                    raise Refusal('CREDENTIAL_CONFLICT')


def _validate_rotated_payload_sizes(root, targets, new):
    for name in sorted({name for name, _key in targets}):
        _rotated_env_payload(root / name, targets, new)


def _preflight_rotation_publish_files(root, targets):
    """Run strict publish()-grade path and 0600 checks before WAL write or ALTER."""
    root = Path(root)
    gen_path = root / GENERATION_FILE
    gen_bytes = read_private_bytes(gen_path) if os.path.lexists(gen_path) else None
    for name in sorted({fn for fn, _key in targets}):
        target = root / name
        if os.path.lexists(target):
            read_private_bytes(target)
    return gen_bytes


def _preflight_fresh_generation_marker(root, targets):
    """Validate .generation.json read-only before fresh rotation or dry-run preview."""
    gen_bytes = _preflight_rotation_publish_files(root, targets)
    if gen_bytes is None:
        return None
    try:
        gen_doc = json.loads(gen_bytes.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise Refusal('UNMANAGED_VOLUME') from exc
    if not isinstance(gen_doc, dict):
        raise Refusal('UNMANAGED_VOLUME')
    if gen_doc.get('rollback_failed') is True:
        raise Refusal('ROLLBACK_FAILED')
    if (
        gen_doc.get('publication_pending')
        or bool(gen_doc.get('pending_compose_services'))
        or (gen_doc.get('complete') is not True and bool(gen_doc.get('adopted')))
    ):
        raise Refusal('UNMANAGED_VOLUME')
    return gen_doc


def _validate_and_normalize_pg_bind(wal_bind, *, require_complete=True):
    if not isinstance(wal_bind, dict):
        raise Refusal('INVALID_ROTATION_RECORD')
    src = wal_bind.get('source')
    tgt = wal_bind.get('target')
    pgdata = wal_bind.get('pgdata')
    if not isinstance(src, str) or not src or not isinstance(tgt, str) or not tgt:
        raise Refusal('INVALID_ROTATION_RECORD')
    if not os.path.isabs(src) or not posixpath.isabs(tgt):
        raise Refusal('INVALID_ROTATION_RECORD')
    norm_tgt = posixpath.normpath(tgt)
    while norm_tgt.startswith('//'):
        norm_tgt = norm_tgt[1:]
    if not norm_tgt.startswith('/'):
        raise Refusal('INVALID_ROTATION_RECORD')
    norm_pg = None
    if pgdata is not None:
        if not isinstance(pgdata, str) or not pgdata or not posixpath.isabs(pgdata):
            raise Refusal('INVALID_ROTATION_RECORD')
        norm_pg = posixpath.normpath(pgdata)
        while norm_pg.startswith('//'):
            norm_pg = norm_pg[1:]
        if not norm_pg.startswith('/'):
            raise Refusal('INVALID_ROTATION_RECORD')
        rel = posixpath.relpath(norm_pg, norm_tgt)
        if rel == '..' or rel.startswith('../'):
            raise Refusal('INVALID_ROTATION_RECORD')
    elif require_complete:
        raise Refusal('INVALID_ROTATION_RECORD')
    norm = dict(wal_bind)
    norm['source'] = os.path.realpath(os.path.abspath(src))
    norm['target'] = norm_tgt
    norm['pgdata'] = norm_pg
    return norm


def _assert_no_interrupted_install_for_rotation(root):
    root = Path(root)
    gen_path = root / GENERATION_FILE
    gen_doc = None
    if root.exists() and os.path.lexists(gen_path):
        _assert_safe_path(gen_path)
        raw_gen = read_private_bytes(gen_path)
        try:
            gen_doc = json.loads(raw_gen.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            gen_doc = {'complete': False, 'files': []}
        if not isinstance(gen_doc, dict):
            gen_doc = {'complete': False, 'files': []}
    if (os.path.lexists(root / PUBLISH_TX)
            or os.path.lexists(root / PUBLISH_COMPOSE_SNAP)
            or os.path.lexists(root / PUBLISH_SNAP_DIR)):
        if (isinstance(gen_doc, dict)
                and gen_doc.get('complete') is True
                and os.path.lexists(root / 'deploy-local.compose.yml')):
            _reconcile_interrupted_publication(root, root / 'deploy-local.compose.yml')
            if os.path.lexists(gen_path):
                gen_doc = _read_generation(root)
    if (os.path.lexists(root / PUBLISH_TX)
            or os.path.lexists(root / PUBLISH_COMPOSE_SNAP)
            or os.path.lexists(root / PUBLISH_SNAP_DIR)
            or os.path.lexists(root / FIRST_PUBLISH_TX)):
        raise Refusal('UNMANAGED_VOLUME')
    if not _has_pending_wal(root):
        if gen_doc is not None:
            if gen_doc.get('rollback_failed') is True:
                raise Refusal('ROLLBACK_FAILED')
            if (
                gen_doc.get('publication_pending')
                or bool(gen_doc.get('pending_compose_services'))
                or (gen_doc.get('complete') is not True and bool(gen_doc.get('adopted')))
            ):
                raise Refusal('UNMANAGED_VOLUME')


def rotate(root, role, backend, *, external=None, regenerate=False, dry_run=False,
           expected_address=None, mode=None, caller_passwords=None, expected_storage=None):
    """Resume under the same project lock. Backend.alter must commit before returning."""
    root = Path(root)
    private_root(root)
    wal = root / WAL
    resume = _has_pending_wal(root)
    if not (regenerate or resume):
        return
    if not dry_run:
        _assert_no_interrupted_install_for_rotation(root)
    if not re.fullmatch(ROLE_RE, role):
        raise Refusal('INVALID_ROTATION_ROLE')
    targets, local_endpoints = _rotation_targets_with_endpoints(
        root, role, external, expected_address=expected_address, mode=mode
    )
    _assert_no_inline_rotation_consumers(root, role, external, targets)
    refs = sorted(f'{name}:{key}' for name, key in targets)
    identity = {'role': role, 'external': external, 'old_secret_ref': refs, 'stage': 'pre-alter'}
    local_endpoint = next(iter(local_endpoints)) if (not external and local_endpoints) else (
        expected_address if not external else None
    )
    if caller_passwords and len(set(caller_passwords)) > 1:
        raise Refusal('CREDENTIAL_CONFLICT')
    _validate_rotated_payload_sizes(root, targets, '0' * 64)
    ext_retire = ('postgres',) if (external and not os.path.lexists(root / 'postgres.env')) else ()
    record = None
    new = None
    if resume:
        record = json.loads(read_private(wal))
        if not isinstance(record, dict):
            raise Refusal('INVALID_ROTATION_RECORD')
        if not record.get('tx_id') or any(record.get(k) != v for k, v in identity.items()):
            raise Refusal('ROTATION_TARGET_CHANGED')
        if external:
            if record.get('local_endpoint') is not None or record.get('pg_bind') is not None:
                raise Refusal('ROTATION_TARGET_CHANGED')
        else:
            if 'local_endpoint' in record:
                wal_ep = record['local_endpoint']
                if not isinstance(wal_ep, str) or not wal_ep:
                    raise Refusal('INVALID_ROTATION_RECORD')
                if (local_endpoints and local_endpoints != {wal_ep}) or (expected_address and wal_ep != expected_address):
                    raise Refusal('CREDENTIAL_CONFLICT')
            if 'pg_bind' in record:
                wal_bind = _validate_and_normalize_pg_bind(
                    record['pg_bind'], require_complete=(expected_storage is None)
                )
                if expected_storage is not None and not _pg_storage_matches(wal_bind, expected_storage, allow_unknown_pgdata=True):
                    raise Refusal('ROTATION_TARGET_CHANGED')
        new = record.get('pending_new_secret')
        if not isinstance(new, str) or not re.fullmatch('[a-f0-9]{64}', new):
            raise Refusal('INVALID_ROTATION_RECORD')
        if caller_passwords and len(set(targets.values())) == 1:
            old_preview = next(iter(targets.values()))
            if old_preview != new and any(pw not in (old_preview, new) for pw in caller_passwords):
                raise Refusal('CREDENTIAL_CONFLICT')
    gen_doc = None
    if not resume:
        if len(set(targets.values())) != 1:
            raise Refusal('CREDENTIAL_CONFLICT')
        gen_doc = _preflight_fresh_generation_marker(root, targets)
    check_host_ep = None
    check_pg_port = None
    if not external:
        cand_ep = local_endpoint
        if resume and isinstance(record, dict) and 'local_endpoint' in record:
            cand_ep = record['local_endpoint']
        cand_host, cand_port = _parse_endpoint_port(cand_ep)
        if cand_host.strip('[]').lower() == 'postgres':
            check_pg_port = cand_port
        else:
            check_host_ep = cand_ep
    if dry_run:
        return
    prev_endpoint = getattr(_PG_STORAGE_TLS, 'expected_endpoint', None)
    prev_pg_port = getattr(_PG_STORAGE_TLS, 'pg_port', None)
    prev_resolved_pgdata = getattr(_PG_STORAGE_TLS, 'resolved_pgdata', None)
    _PG_STORAGE_TLS.expected_endpoint = check_host_ep
    _PG_STORAGE_TLS.pg_port = check_pg_port
    _PG_STORAGE_TLS.resolved_pgdata = None
    try:
        if resume:
            sync_dir(root)
            verified = backend.login(role, new)
            if verified is not True:
                if verified is not False:
                    raise Refusal('ROTATION_LOGIN_FAILED')
                if new in targets.values() or len(set(targets.values())) != 1:
                    raise Refusal('ROTATION_LOGIN_FAILED')
                old = next(iter(targets.values()))
                if caller_passwords and any(pw != old for pw in caller_passwords):
                    raise Refusal('CREDENTIAL_CONFLICT')
                verified_old = backend.login(role, old)
                if verified_old is False:
                    raise Refusal('CREDENTIAL_CONFLICT')
                if verified_old is not True:
                    raise Refusal('ROTATION_LOGIN_FAILED')
                check_admin = getattr(backend, 'check_admin', None)
                if callable(check_admin):
                    check_admin()
                _validate_rotated_payload_sizes(root, targets, new)
                _preflight_rotation_publish_files(root, targets)
                backend.alter(f'ALTER USER "{role}" PASSWORD %s', new)
                if backend.login(role, new) is not True:
                    raise Refusal('ROTATION_LOGIN_FAILED')
        else:
            old = next(iter(targets.values()))
            if backend.login(role, old) is not True:
                raise Refusal('AUTH_REJECTED')
            check_admin = getattr(backend, 'check_admin', None)
            if callable(check_admin):
                check_admin()
            new = secrets.token_hex(32)
            _validate_rotated_payload_sizes(root, targets, new)
            record = dict(identity, tx_id=secrets.token_hex(16), pending_new_secret=new)
            if not external and local_endpoint:
                record['local_endpoint'] = local_endpoint
            wal_storage = dict(expected_storage) if isinstance(expected_storage, dict) else expected_storage
            resolved_pgdata = getattr(_PG_STORAGE_TLS, 'resolved_pgdata', None)
            if isinstance(wal_storage, dict) and wal_storage.get('pgdata') is None and resolved_pgdata:
                wal_storage['pgdata'] = resolved_pgdata
                if getattr(_PG_STORAGE_TLS, 'expected', None) is expected_storage:
                    _PG_STORAGE_TLS.expected = wal_storage
            if not external and wal_storage is not None:
                record['pg_bind'] = wal_storage
            if isinstance(gen_doc, dict):
                if gen_doc.get('adopted'):
                    record['adopted'] = True
                if isinstance(gen_doc.get('database_mode'), str) and gen_doc['database_mode']:
                    record['database_mode'] = gen_doc['database_mode']
                if 'prebuilt' in gen_doc:
                    record['prebuilt'] = bool(gen_doc['prebuilt'])
            atomic_write(wal, json.dumps(record, sort_keys=True))
            backend.alter(f'ALTER USER "{role}" PASSWORD %s', new)
            if backend.login(role, new) is not True:
                raise Refusal('ROTATION_LOGIN_FAILED')
    finally:
        _PG_STORAGE_TLS.expected_endpoint = prev_endpoint
        _PG_STORAGE_TLS.pg_port = prev_pg_port
        _PG_STORAGE_TLS.resolved_pgdata = prev_resolved_pgdata
    _validate_rotated_payload_sizes(root, targets, new)
    publish_adopted = True if record.get('adopted') else None
    publish_db_mode = record.get('database_mode') if isinstance(record.get('database_mode'), str) else None
    publish_prebuilt = bool(record.get('prebuilt')) if 'prebuilt' in record else None
    target_files = sorted({name for name, key in targets})
    for idx, name in enumerate(target_files):
        path = root / name
        stem, data, _text = _rotated_env_payload(path, targets, new)
        publish(
            root,
            {stem: data},
            retire=ext_retire if idx == len(target_files) - 1 else (),
            adopted=publish_adopted,
            mark_complete=(idx == len(target_files) - 1),
            prebuilt=publish_prebuilt,
            database_mode=publish_db_mode,
        )
    wal.unlink()
    sync_dir(root)


FIRST_PUBLISH_TX = '.external-publish.pending.json'
WEBSITE_INIT_PENDING = '.website-db-init.pending.json'
ALLOWED_PUBLISH_SNAP_FILENAMES = MANAGED_ENV_FILENAMES | {GENERATION_FILE, FIRST_PUBLISH_TX, WEBSITE_INIT_PENDING}
PUBLISH_TX = '.install-publish.pending.json'
PUBLISH_COMPOSE_SNAP = '.install-publish.compose.snapshot'
PUBLISH_SNAP_DIR = '.install-publish.snaps'
EXTERNAL_STAGE_DIR = '.external-stage.pending'
PUBLISH_LIVE_STAGE_DIR = '.publish-stage.pending'
RESTORE_STAGE_DIR = '.restore-live.stage'
EXTERNAL_ACTIVE_BIND_KEYS = ('paths.rustfs_dir', 'paths.redis_dir', 'paths.mega2_data_dir')
ROLE_RE = r'[A-Za-z_][A-Za-z_0-9.-]{0,62}'
SSLMODES = ('disable', 'allow', 'prefer', 'require', 'verify-ca', 'verify-full')


def _pg_query_params(query):
    if not query:
        return []
    pairs = []
    for item in query.split('&'):
        if '=' not in item:
            raise ValueError()
        raw_k, raw_v = item.split('=', 1)
        pairs.append((unquote(raw_k, errors='strict'), unquote(raw_v, errors='strict')))
    return pairs


def pg_parts(value):
    try:
        uri = urlsplit(checked(value))
        if (uri.scheme not in ('postgres', 'postgresql') or not uri.hostname or uri.fragment
                or not uri.username or not uri.password or uri.netloc.count('@') != 1 or not uri.path.startswith('/')
                or re.search(r'\s|%(?![0-9a-fA-F]{2})', value) or uri.port == 0):
            raise ValueError()
        checked(unquote(value, errors='strict'))
        role = unquote(uri.username, errors='strict')
        db = unquote(uri.path[1:], errors='strict')
        if not all(re.fullmatch('[a-zA-Z_][a-zA-Z_0-9.-]{0,62}', part) for part in (role, db)):
            raise ValueError()
        params = _pg_query_params(uri.query)
        if (len(dict(params)) != len(params) or any(k not in ('sslmode', 'sslrootcert', 'sslcert', 'sslkey',
                'application_name', 'connect_timeout', 'channel_binding', 'target_session_attrs') for k, v in params)):
            raise ValueError()
        if dict(params).get('sslmode', 'prefer') not in SSLMODES:
            raise ValueError()
        return role, db, (uri.hostname, uri.port or 5432)
    except (ValueError, UnicodeError):
        raise Refusal('INVALID_EXTERNAL_DSN') from None


def with_sslmode(value, sslmode):
    pg_parts(value)
    if sslmode is not None and sslmode not in SSLMODES:
        raise Refusal('INVALID_SSLMODE')
    uri = urlsplit(value)
    if not sslmode or 'sslmode' in dict(_pg_query_params(uri.query)):
        return value
    query = (uri.query + '&' if uri.query else '') + 'sslmode=' + sslmode
    return urlunsplit(uri._replace(query=query))


def external_plan(values, mode, *, needs_mega2_migration=False):
    required(mode, False)
    sslmode = values.get('database.sslmode')
    if sslmode is not None and sslmode not in SSLMODES:
        raise Refusal('INVALID_SSLMODE')
    prebuilt = values.get('database.external_prebuilt', False)
    if type(prebuilt) is not bool:
        raise Refusal('INVALID_PREBUILT')
    names = ['admin', 'mega2', 'views', 'export', 'mega2_migrator']
    mandatory = {'admin', 'mega2'}
    if needs_mega2_migration:
        mandatory.add('mega2_migrator')
    if mode == 'megaui':
        names.append('megaui')
        mandatory.add('megaui')
        if not prebuilt:
            names.extend(('migrator', 'db_init_admin'))
            mandatory.update(('migrator', 'db_init_admin'))
    urls = {}
    for name in names:
        value = values.get('database.external_' + name + '_url')
        if value:
            urls[name] = with_sslmode(value, sslmode)
        elif name in mandatory:
            raise Refusal('EXTERNAL_PG_MISSING_' + name.upper() + '_URL')
    urls.setdefault('export', urls['admin'])
    parts = {name: pg_parts(value) for name, value in urls.items()}
    if len({p[2] for p in parts.values()}) != 1:
        raise Refusal('EXTERNAL_PG_CLUSTER_MISMATCH')
    for identity, target in (('migrator', 'megaui'), ('mega2_migrator', 'mega2')):
        if identity in parts and parts[identity][1] != parts[target][1]:
            raise Refusal('MIGRATOR_TARGET_MISMATCH')
    business = {name: parts[name][:2] for name in ('mega2', 'megaui', 'views') if name in urls}
    logins = {role for role, _ in business.values()}
    if any(parts[k][0] in logins for k in parts if k not in business) or values.get('database.external_object_owner_role') in logins:
        raise Refusal('EXTERNAL_PG_ROLE_OVERLAP')
    databases = sorted({db for _, db in business.values()})
    if set(databases) & {'postgres', 'template0', 'template1'}:
        raise Refusal('MAINTENANCE_DATABASE')
    return {'mode': mode, 'prebuilt': prebuilt, 'urls': urls, 'business': business,
            'roles': {k: v[0] for k, v in parts.items()}, 'managed_dbs': databases,
            'owner': values.get('database.external_object_owner_role')}


def check_business(plan, connect, db_exists=None):
    web_exists = None
    for key in plan['business']:
        try:
            ok = connect(plan['urls'][key], 'SELECT current_database()') is True
        except Refusal as exc:
            if exc.code != 'PROBE_FAILED':
                raise
            ok = False
        if ok:
            if key == 'megaui':
                web_exists = True
            continue
        if key == 'megaui' and not plan['prebuilt'] and db_exists is not None:
            if db_exists(plan['urls']['db_init_admin'], plan['business']['megaui'][1]) is False:
                web_exists = False
                continue
        raise Refusal('EXTERNAL_PG_BUSINESS_UNREACHABLE')
    return web_exists


ROLE_SQL = """SELECT oid::bigint AS oid, rolname AS role, rolsuper AS superuser,
 rolinherit AS inherit, rolcanlogin AS login, rolcreaterole AS create_role,
 rolcreatedb AS create_db, rolbypassrls AS bypass_rls, rolconnlimit AS connlimit,
 CASE WHEN current_setting('server_version_num')::int >= 160000
      THEN pg_has_role(oid, 'pg_signal_backend', 'USAGE')
      ELSE pg_has_role(oid, 'pg_signal_backend', 'MEMBER')
 END AS signal FROM pg_catalog.pg_roles"""
MEMBER_SQL = """SELECT m.grantor::bigint AS grantor_oid,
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
 FROM pg_catalog.pg_auth_members m ORDER BY 1, 2, 3, 4, 5, 6, 7, 8"""
DB_SQL = """SELECT d.datname AS db, d.oid::bigint AS db_oid, pg_get_userbyid(d.datdba) AS owner, d.datacl AS acl, d.datallowconn AS datallowconn, d.datconnlimit AS datconnlimit,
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
 FROM pg_catalog.pg_database d"""
ACL_SQL = """SELECT nspname AS schema, n.nspowner::bigint AS nspowner, nspacl, relname, relacl, pg_get_userbyid(relowner) AS owner,
 c.relkind AS kind, n.oid::bigint AS nspoid, c.oid::bigint AS reloid
 FROM pg_namespace n LEFT JOIN pg_class c ON c.relnamespace=n.oid
 WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
 ORDER BY nspname, relname NULLS FIRST"""
DEFAULT_ACL_SQL = """SELECT pg_get_userbyid(d.defaclrole) AS role,
 COALESCE(n.nspname, '') AS schema, d.defaclobjtype AS objtype, d.defaclacl AS acl
 FROM pg_catalog.pg_default_acl d
 LEFT JOIN pg_catalog.pg_namespace n ON n.oid = d.defaclnamespace
 ORDER BY 1, 2, 3"""
CREATE_SQL = "SELECT has_schema_privilege(current_user, 'public', 'CREATE') AS allowed"
DB_CREATE_SQL = "SELECT has_database_privilege(current_user, current_database(), 'CREATE') AS allowed"
SCHEMA_PRIVS_SQL = """SELECT r.rolname AS role,
 has_schema_privilege(r.oid, 'public', 'USAGE') AS has_usage,
 has_schema_privilege(r.oid, 'public', 'CREATE') AS has_create
 FROM pg_catalog.pg_roles r WHERE r.oid IN ({oids}) ORDER BY r.rolname"""


def _acl_entry_privs(acl):
    privs = {}
    for item in acl or ():
        if not isinstance(item, str) or '=' not in item:
            continue
        if item.startswith('"'):
            i = 1
            chars = []
            while i < len(item):
                if item[i] == '"':
                    if i + 1 < len(item) and item[i + 1] == '"':
                        chars.append('"')
                        i += 2
                        continue
                    i += 1
                    break
                chars.append(item[i])
                i += 1
            if i >= len(item) or item[i] != '=' or not chars:
                continue
            grantee = ''.join(chars)
            rest = item[i + 1:]
        else:
            grantee, _, rest = item.partition('=')
            if not grantee:
                continue
        perm_part, sep, _ = rest.partition('/')
        if not sep:
            continue
        privs.setdefault(grantee, set()).update(ch for ch in perm_part if ch != '*')
    return privs


def _acl_grantees(acl):
    return set(_acl_entry_privs(acl))


def _acl_sort_key(row):
    return (row.get('schema') or '', row.get('nspowner') or 0,
            row.get('relname') or '', row.get('owner') or '',
            json.dumps(row, sort_keys=True))


def _stable_db_row(row):
    return {k: v for k, v in row.items() if k != 'active'}


def _catalog_rows(rows):
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise Refusal('EXTERNAL_PG_CATALOG_UNREADABLE')
    return rows


def _role_catalog(rows):
    catalog = {}
    seen_oids = set()
    for row in _catalog_rows(rows):
        role = row.get('role')
        oid = row.get('oid')
        if (not isinstance(role, str) or not role or role in catalog
                or type(oid) is not int or oid <= 0 or oid in seen_oids
                or not all(k in row for k in (
                    'superuser', 'inherit', 'login', 'create_role', 'create_db',
                    'bypass_rls', 'connlimit', 'signal'))
                or type(row['superuser']) is not bool or type(row['inherit']) is not bool
                or type(row['login']) is not bool or type(row['create_role']) is not bool
                or type(row['create_db']) is not bool or type(row['bypass_rls']) is not bool
                or type(row['signal']) is not bool or type(row['connlimit']) is not int):
            raise Refusal('EXTERNAL_PG_CATALOG_UNREADABLE')
        seen_oids.add(oid)
        catalog[role] = copy.deepcopy(row)
    return catalog


def _member_catalog(rows):
    out = []
    for row in _catalog_rows(rows):
        grantor_oid = row.get('grantor_oid')
        if (type(grantor_oid) is not int or grantor_oid <= 0
                or not isinstance(row.get('member'), str) or not row['member']
                or not isinstance(row.get('parent'), str) or not row['parent']
                or not all(k in row and type(row[k]) is bool
                           for k in ('admin', 'direct_inherit', 'direct_set', 'inherit', 'set_option'))):
            raise Refusal('EXTERNAL_PG_CATALOG_UNREADABLE')
        out.append(copy.deepcopy(row))
    return sorted(out, key=lambda r: (
        r['grantor_oid'], r['member'], r['parent'], r['admin'],
        r['direct_inherit'], r['direct_set'], r['inherit'], r['set_option'],
        json.dumps(r, sort_keys=True)))


def _db_setting_ok(entry):
    return (isinstance(entry, dict) and set(entry.keys()) == {'role', 'config'}
            and type(entry['role']) is int and entry['role'] >= 0
            and (entry['config'] is None or (isinstance(entry['config'], list)
                                            and all(isinstance(x, str) for x in entry['config']))))


def _db_catalog(rows):
    instances = {}
    for row in _catalog_rows(rows):
        db = row.get('db')
        if (not isinstance(db, str) or not db or db in instances
                or not all(k in row for k in (
                    'db_oid', 'owner', 'acl', 'datallowconn', 'datconnlimit', 'settings', 'public_connect',
                    'direct_oids', 'grantee_oids', 'active', 'dependencies'))
                or type(row.get('db_oid')) is not int or row['db_oid'] <= 0
                or (row['owner'] is not None and not isinstance(row['owner'], str))
                or type(row['datallowconn']) is not bool
                or type(row['datconnlimit']) is not int
                or type(row['public_connect']) is not bool
                or not isinstance(row['settings'], list)
                or any(not _db_setting_ok(entry) for entry in row['settings'])
                or any(not isinstance(row[k], list) or any(type(x) is not int or x <= 0 for x in row[k])
                       for k in ('direct_oids', 'grantee_oids'))
                or any(not isinstance(row[k], list) or any(not isinstance(x, str) for x in row[k])
                       for k in ('active', 'dependencies'))
                or (row['acl'] is not None and (not isinstance(row['acl'], list)
                                               or any(not isinstance(x, str) for x in row['acl'])))):
            raise Refusal('EXTERNAL_PG_CATALOG_UNREADABLE')
        instances[db] = copy.deepcopy(row)
    return instances


def _acl_value_ok(val):
    return val is None or (isinstance(val, list) and all(isinstance(x, str) for x in val))


def _acl_catalog(rows):
    out = []
    for row in _catalog_rows(rows):
        if (not isinstance(row.get('schema'), str) or not row['schema']
                or type(row.get('nspowner')) is not int or row['nspowner'] <= 0
                or type(row.get('nspoid')) is not int or row['nspoid'] <= 0
                or not all(k in row for k in ('nspacl', 'relname', 'relacl', 'owner', 'kind', 'nspoid', 'reloid'))
                or not _acl_value_ok(row['nspacl']) or not _acl_value_ok(row['relacl'])
                or (row['owner'] is not None and not isinstance(row['owner'], str))):
            raise Refusal('EXTERNAL_PG_CATALOG_UNREADABLE')
        if row['relname'] is None:
            if (row['relacl'] is not None or row['owner'] is not None
                    or row['kind'] is not None or row['reloid'] is not None):
                raise Refusal('EXTERNAL_PG_CATALOG_UNREADABLE')
        else:
            if (not isinstance(row['relname'], str) or not row['relname']
                    or not isinstance(row['kind'], str) or not row['kind']
                    or type(row['reloid']) is not int or row['reloid'] <= 0):
                raise Refusal('EXTERNAL_PG_CATALOG_UNREADABLE')
        out.append(copy.deepcopy(row))
    return sorted(out, key=_acl_sort_key)


def _default_acl_catalog(rows):
    out = []
    for row in _catalog_rows(rows):
        if (not isinstance(row.get('role'), str) or not row['role']
                or not isinstance(row.get('schema'), str)
                or not isinstance(row.get('objtype'), str) or not row['objtype']
                or 'acl' not in row or not _acl_value_ok(row['acl'])):
            raise Refusal('EXTERNAL_PG_CATALOG_UNREADABLE')
        out.append(copy.deepcopy(row))
    return sorted(out, key=lambda r: (
        r['role'], r['schema'], r['objtype'], json.dumps(r, sort_keys=True)))


def _read_batch(read, url, db, queries):
    if read is _RAW_PG_READ:
        return pg_read_batch(url, db, queries)
    return {key: read(url, db, sql) for key, sql in queries.items()}


def _effective_b_roles(linked, members, admin, managed=()):
    filtered = [
        row for row in members
        if not (admin and row.get('member') == admin
                and row.get('inherit') is False
                and row.get('parent') in managed)
    ]
    seeds = _member_closure(linked, filtered, upward=False, inherit_only=False)
    return inherited(seeds, filtered)


def _check_unrelated_dbs(instances, managed_dbs, group, members=(), admin=None, managed=(), oid_to_role=None):
    oid_lookup = oid_to_role or {}
    for db, row in instances.items():
        if db not in managed_dbs and db != 'postgres':
            direct_roles = {oid_lookup[oid] for oid in row['direct_oids'] if oid in oid_lookup}
            grantee_roles = {oid_lookup[oid] for oid in row['grantee_oids'] if oid in oid_lookup}
            grantees = grantee_roles | _acl_grantees(row.get('acl'))
            setting_roles = set()
            for entry in row['settings']:
                if entry['role'] != 0:
                    role_name = oid_lookup.get(entry['role'])
                    require(isinstance(role_name, str) and bool(role_name), 'EXTERNAL_PG_CATALOG_UNREADABLE')
                    setting_roles.add(role_name)
            linked = (set(row['active']) | set(row['dependencies'])
                      | direct_roles | grantees | setting_roles
                      | ({row['owner']} if row.get('owner') else set()))
            b_group = _effective_b_roles(linked, members, admin, managed)
            require(group.isdisjoint(b_group), 'EXTERNAL_PG_SHARED_ROLE')


def identifiers(names):
    return ', '.join('"' + checked(name).replace('"', '""') + '"' for name in sorted(names))


def require(condition, code='EXTERNAL_PG_ROLE_PRECHECK_FAILED'):
    if not condition:
        raise Refusal(code)


def _member_closure(seeds, members, *, upward=True, inherit_only=False):
    src, dst = ('member', 'parent') if upward else ('parent', 'member')
    group = set(seeds)
    while True:
        nxt = {
            row[dst] for row in members
            if row[src] in group and (not inherit_only or row.get('inherit') is True)
        }
        if nxt <= group:
            return group
        group.update(nxt)


def inherited(logins, members):
    return _member_closure(logins, members, upward=True, inherit_only=False)


def usable_inherited(logins, members):
    return _member_closure(logins, members, upward=True, inherit_only=True)


def _set_reachable(logins, members):
    """Roles the session can actually assume via SET ROLE chains."""
    group = set(logins)
    while True:
        nxt = {
            row['parent'] for row in members
            if row['member'] in group and row.get('set_option') is True
        }
        if nxt <= group:
            return group
        group.update(nxt)


def allowed_absent_dbs(plan, absent_dbs=()):
    other_dbs = {db for key, (_, db) in plan['business'].items() if key != 'megaui'}
    allowed_absent = set()
    if not plan['prebuilt'] and 'megaui' in plan['business']:
        web_db = plan['business']['megaui'][1]
        if web_db in set(absent_dbs) and web_db not in other_dbs:
            allowed_absent.add(web_db)
    return allowed_absent


def _role_precheck(plan, read, absent_dbs=()):
    """Return a read-only preimage, proposed fence, and verified DB catalog."""
    business_roles = {role for role, db in plan['business'].values()}
    managed = set(business_roles)
    roles = plan['roles']
    configured_controls = {role for key, role in roles.items() if key not in plan['business']}
    controls = set(configured_controls)
    explicit_owner = plan['owner']
    require(
        managed and controls.isdisjoint(managed) and (not explicit_owner or explicit_owner not in managed),
        'EXTERNAL_PG_ROLE_OVERLAP',
    )
    allowed_absent = allowed_absent_dbs(plan, absent_dbs)
    existing_dbs = [db for db in plan['managed_dbs'] if db not in allowed_absent]
    admin = roles['admin']
    url = plan['urls']['admin']
    pg_batch1 = _read_batch(read, url, 'postgres', {'roles': ROLE_SQL, 'members': MEMBER_SQL, 'dbs': DB_SQL})
    catalog = _role_catalog(pg_batch1['roles'])
    members = _member_catalog(pg_batch1['members'])
    instances = _db_catalog(pg_batch1['dbs'])
    require(all(db not in instances for db in allowed_absent), 'EXTERNAL_PG_CATALOG_CHANGED')
    require('postgres' in instances and set(existing_dbs) <= instances.keys())
    acl_by_db = {}
    default_acl_by_db = {}
    for db in existing_dbs:
        db_batch1 = _read_batch(read, url, db, {'acl': ACL_SQL, 'default_acl': DEFAULT_ACL_SQL})
        acl_by_db[db] = _acl_catalog(db_batch1['acl'])
        default_acl_by_db[db] = _default_acl_catalog(db_batch1['default_acl'])
        require(any(obj.get('schema') == 'public' for obj in acl_by_db[db]), 'EXTERNAL_PG_PUBLIC_SCHEMA_REQUIRED')
        owners = {obj['owner'] for obj in acl_by_db[db] if obj.get('relname')}
        for o in owners:
            require(o in catalog)
            require(catalog[o]['superuser'] is False, 'EXTERNAL_PG_SUPERUSER_FORBIDDEN')
    website_db_oid = None
    inferred_owners = set()
    if not plan['prebuilt'] and 'megaui' in plan['business'] and plan['business']['megaui'][1] not in allowed_absent:
        web_db = plan['business']['megaui'][1]
        website_db_oid = instances[web_db]['db_oid']
        inferred_owners = {obj['owner'] for obj in acl_by_db[web_db] if obj.get('relname')}
    if explicit_owner:
        require(explicit_owner in catalog)
        require(catalog[explicit_owner]['superuser'] is False, 'EXTERNAL_PG_SUPERUSER_FORBIDDEN')
    allowed_owners = inferred_owners | ({explicit_owner} if explicit_owner else set())
    require(allowed_owners.isdisjoint(business_roles), 'EXTERNAL_PG_ROLE_OVERLAP')
    for owner in sorted(allowed_owners):
        if owner in configured_controls:
            controls.add(owner)
        elif catalog[owner]['login'] is True:
            managed.add(owner)
        else:
            controls.add(owner)
    require(controls.isdisjoint(managed), 'EXTERNAL_PG_ROLE_OVERLAP')
    owner_only = allowed_owners - set(roles.values())
    for role in managed | controls:
        require(role in catalog)
        require(catalog[role]['superuser'] is False, 'EXTERNAL_PG_SUPERUSER_FORBIDDEN')
        require(catalog[role]['login'] is True or role in owner_only, 'EXTERNAL_PG_LOGIN_REQUIRED')
    require(catalog[admin]['create_role'] is True, 'EXTERNAL_PG_CREATEROLE_REQUIRED')
    admin_managed_edges = [
        m for m in members
        if m.get('member') == admin and m.get('parent') in managed
    ]
    require(managed <= {
        m['parent'] for m in admin_managed_edges
        if m.get('admin') is True
    }, 'EXTERNAL_PG_ADMIN_OPTION_REQUIRED')
    require(all(m.get('inherit') is False for m in admin_managed_edges), 'EXTERNAL_PG_ADMIN_INHERIT_FORBIDDEN')
    require(catalog[admin]['signal'] is True, 'EXTERNAL_PG_SIGNAL_BACKEND_REQUIRED')
    migrator_chain = set()
    if 'megaui' in plan['business'] and 'migrator' in roles:
        migrator_role = roles['migrator']
        migrator_chain = {
            r for r in usable_inherited({migrator_role}, members)
            if r == migrator_role or not catalog[r]['login']
        }
    for member in members:
        parent = member['parent']
        if parent in managed:
            allowed_members = managed | {admin}
            if parent in allowed_owners and parent not in business_roles:
                allowed_members = allowed_members | migrator_chain
            if member['member'] not in allowed_members:
                raise Refusal('EXTERNAL_PG_SHARED_ROLE')
    if 'mega2_migrator' in roles:
        limit = catalog[roles['mega2_migrator']]['connlimit']
        require(limit == -1 or limit >= 4, 'EXTERNAL_PG_MIGRATOR_CONNLIMIT_LOW')
    if allowed_absent:
        creator = roles['db_init_admin']
        require(catalog[creator]['create_db'] is True, 'EXTERNAL_PG_CREATEDB_REQUIRED')
        for r in (roles['migrator'], creator, plan['business']['megaui'][0]):
            limit = catalog[r]['connlimit']
            require(limit == -1 or limit >= 1, 'EXTERNAL_PG_MIGRATOR_CONNLIMIT_LOW')
        if creator != admin:
            require(admin in _set_reachable({creator}, members), 'EXTERNAL_PG_OWNER_TRANSFER_REQUIRED')
    if 'megaui' in plan['business'] and 'migrator' in roles:
        require(allowed_owners.isdisjoint(business_roles), 'EXTERNAL_PG_ROLE_OVERLAP')
        require(allowed_owners <= usable_inherited({roles['migrator']}, members),
                'EXTERNAL_PG_OWNER_UNREACHABLE')
    elif explicit_owner and 'migrator' in roles:
        require(explicit_owner in usable_inherited({roles['migrator']}, members),
                'EXTERNAL_PG_OWNER_UNREACHABLE')
    group = inherited(managed, members)
    require(controls.isdisjoint(group), 'EXTERNAL_PG_ROLE_OVERLAP')
    state = {
        'orig_managed_db_acl': {},
        'orig_managed_db_settings': {},
        'orig_connlimit': {},
        'orig_schema_table_acl': {},
        'orig_default_acl': copy.deepcopy(default_acl_by_db),
        'orig_role_connlimits': {r: catalog[r]['connlimit'] for r in sorted(managed | controls)},
        'orig_role_privs': {
            r: {
                'oid': catalog[r]['oid'],
                'superuser': catalog[r]['superuser'],
                'inherit': catalog[r]['inherit'],
                'create_role': catalog[r]['create_role'],
                'create_db': catalog[r]['create_db'],
                'login': catalog[r]['login'],
                'bypass_rls': catalog[r]['bypass_rls'],
                'connlimit': catalog[r]['connlimit'],
                'signal': catalog[r]['signal'],
            }
            for r in sorted(managed | controls)
        },
        'orig_role_memberships': copy.deepcopy(members),
        'absent_dbs': sorted(allowed_absent),
        'lock_phase': 'unmodified',
        'apply_order': list(existing_dbs),
    }
    statements = []
    control_oids = {catalog[r]['oid'] for r in controls}
    managed_oids = {catalog[r]['oid'] for r in managed}
    group_oids = {catalog[r]['oid'] for r in group if r in catalog}
    for db in existing_dbs:
        info = instances[db]
        require(info['datallowconn'] is True, 'EXTERNAL_PG_BUSINESS_UNREACHABLE')
        direct_oids = set(info['direct_oids'])
        require(info['owner'] == admin, 'EXTERNAL_PG_REVOKE_AUTHORITY_REQUIRED')
        for name in ('migrator', 'mega2_migrator'):
            if name in roles:
                require(catalog[roles[name]]['oid'] in direct_oids,
                        'EXTERNAL_PG_MIGRATOR_CONNECT_REQUIRED')
        require(info['public_connect'] is False, 'EXTERNAL_PG_DIRECT_CONNECT_REQUIRED')
        require(control_oids <= direct_oids and direct_oids <= managed_oids | control_oids,
                'EXTERNAL_PG_DIRECT_CONNECT_REQUIRED')
        require(group_oids.isdisjoint(direct_oids - managed_oids), 'EXTERNAL_PG_DIRECT_CONNECT_REQUIRED')
        state['orig_managed_db_acl'][db] = copy.deepcopy(info['acl'])
        state['orig_managed_db_settings'][db] = copy.deepcopy(info['settings'])
        state['orig_connlimit'][db] = info['datconnlimit']
        objects = acl_by_db[db]
        state['orig_schema_table_acl'][db] = objects
        statements.append(f'REVOKE CONNECT ON DATABASE {identifiers([db])} FROM PUBLIC, {identifiers(managed)}')
    for name, (role, db) in plan['business'].items():
        if db in allowed_absent:
            continue
        create_rows = _catalog_rows(read(plan['urls'][name], db, CREATE_SQL))
        if len(create_rows) != 1 or type(create_rows[0].get('allowed')) is not bool:
            raise Refusal('EXTERNAL_PG_CATALOG_UNREADABLE')
        require(create_rows[0]['allowed'] is True, 'EXTERNAL_PG_SCHEMA_CREATE_REQUIRED')
    if 'megaui' in plan['business'] and 'migrator' in roles:
        web_db = plan['business']['megaui'][1]
        if web_db not in allowed_absent:
            db_create_rows = _catalog_rows(read(plan['urls']['migrator'], web_db, DB_CREATE_SQL))
            if len(db_create_rows) != 1 or type(db_create_rows[0].get('allowed')) is not bool:
                raise Refusal('EXTERNAL_PG_CATALOG_UNREADABLE')
            require(db_create_rows[0]['allowed'] is True, 'EXTERNAL_PG_DB_CREATE_REQUIRED')
            schema_roles = sorted(
                {plan['business']['megaui'][0], roles['migrator']}
                | ({explicit_owner} if explicit_owner else set())
            )
            schema_oid_list = ', '.join(str(int(catalog[r]['oid'])) for r in schema_roles)
            priv_rows = _catalog_rows(read(url, web_db, SCHEMA_PRIVS_SQL.format(oids=schema_oid_list)))
            priv_by_role = {}
            for pr in priv_rows:
                rname = pr.get('role')
                if (not isinstance(rname, str) or not rname or rname in priv_by_role
                        or type(pr.get('has_usage')) is not bool
                        or type(pr.get('has_create')) is not bool):
                    raise Refusal('EXTERNAL_PG_CATALOG_UNREADABLE')
                priv_by_role[rname] = (pr['has_usage'], pr['has_create'])
            require(set(priv_by_role.keys()) == set(schema_roles), 'EXTERNAL_PG_CATALOG_UNREADABLE')
            require(
                all(priv_by_role[r] == (True, True) for r in schema_roles),
                'EXTERNAL_PG_SCHEMA_PRIV_REQUIRED',
            )
            if not plan['prebuilt']:
                app_role = plan['business']['megaui'][0]
                effective_app = usable_inherited({app_role}, members)
                req_default_roles = ({roles['migrator']} | allowed_owners) - {app_role}
                table_chars = {r: set() for r in req_default_roles}
                seq_chars = {r: set() for r in req_default_roles}
                for row in default_acl_by_db[web_db]:
                    for_role = row.get('role')
                    if for_role not in req_default_roles or row.get('schema') != 'public':
                        continue
                    privs_by_grantee = _acl_entry_privs(row.get('acl'))
                    granted = set()
                    for grantee in effective_app:
                        granted.update(privs_by_grantee.get(grantee, ()))
                    if row.get('objtype') == 'r':
                        table_chars[for_role].update(granted)
                    elif row.get('objtype') == 'S':
                        seq_chars[for_role].update(granted)
                require(
                    all({'a', 'r', 'w', 'd'} <= table_chars[r] and {'r', 'U'} <= seq_chars[r]
                        for r in req_default_roles),
                    'EXTERNAL_PG_DEFAULT_PRIVS_REQUIRED',
                )
    oid_to_role = {info['oid']: name for name, info in catalog.items()}
    _check_unrelated_dbs(instances, existing_dbs, group, members, admin, managed, oid_to_role=oid_to_role)
    acl_by_db2 = {}
    default_acl_by_db2 = {}
    for db in existing_dbs:
        db_batch2 = _read_batch(read, url, db, {'acl': ACL_SQL, 'default_acl': DEFAULT_ACL_SQL})
        acl_by_db2[db] = _acl_catalog(db_batch2['acl'])
        default_acl_by_db2[db] = _default_acl_catalog(db_batch2['default_acl'])
    pg_batch2 = _read_batch(read, url, 'postgres', {'roles': ROLE_SQL, 'members': MEMBER_SQL, 'dbs': DB_SQL})
    catalog2 = _role_catalog(pg_batch2['roles'])
    members2 = _member_catalog(pg_batch2['members'])
    instances2 = _db_catalog(pg_batch2['dbs'])
    require(all(db not in instances2 for db in allowed_absent), 'EXTERNAL_PG_CATALOG_CHANGED')
    oid_to_role2 = {info['oid']: name for name, info in catalog2.items()}
    _check_unrelated_dbs(instances2, existing_dbs, inherited(managed, members2), members2, admin, managed,
                         oid_to_role=oid_to_role2)
    require(acl_by_db == acl_by_db2, 'EXTERNAL_PG_CATALOG_CHANGED')
    require(default_acl_by_db == default_acl_by_db2, 'EXTERNAL_PG_CATALOG_CHANGED')
    require(catalog == catalog2, 'EXTERNAL_PG_CATALOG_CHANGED')
    require(members == members2, 'EXTERNAL_PG_CATALOG_CHANGED')
    require({db: _stable_db_row(r) for db, r in instances.items()}
            == {db: _stable_db_row(r) for db, r in instances2.items()},
            'EXTERNAL_PG_CATALOG_CHANGED')
    require(all(instances2[db]['datallowconn'] is True for db in existing_dbs),
            'EXTERNAL_PG_CATALOG_CHANGED')
    snapshot = {'managed_roles': sorted(managed), 'control_and_migrator_roles': sorted(controls),
                'absent_dbs': sorted(allowed_absent), 'website_inferred_owners': sorted(inferred_owners),
                'website_owner_logins': {r: bool(catalog[r]['login']) for r in sorted(owner_only)},
                'website_db_oid': website_db_oid,
                'external_pg_lock_state': state, 'statements': statements}
    return snapshot, instances2, members2


def role_precheck(plan, read, absent_dbs=()):
    """Return a read-only preimage and proposed fence. Never execute the fence here."""
    return _role_precheck(plan, read, absent_dbs=absent_dbs)[0]


def external_preflight(values, mode, read, *, dump_args=(), absent_dbs=()):
    from . import pg_precheck
    plan = external_plan(values, mode)
    snapshot, instances, members = _role_precheck(plan, read, absent_dbs=absent_dbs)
    pg_precheck.precheck(
        values, mode, read, dump_args=dump_args, absent_dbs=snapshot['absent_dbs'],
        expected_acls=snapshot['external_pg_lock_state']['orig_schema_table_acl'],
        expected_dbs=instances,
        expected_members=members,
        expected_default_acls=snapshot['external_pg_lock_state']['orig_default_acl'],
    )
    return snapshot


def external_env(plan, values):
    keys = required(plan['mode'], False)
    creds = {k: checked(values[k]) if values.get(k) else secrets.token_hex(32) for k in keys}
    if plan['mode'] == 'megaui':
        creds.update({key: values[key] for key in WEB_SECRETS.values() if values.get(key)})
    env = service_env(plan['mode'], creds)
    urls = plan['urls']
    env['mega2']['MEGA_DATABASE__DB_URL'] = urls['mega2']
    if 'views' in urls:
        env['mega2']['MEGA_DATABASE__VIEWS_URL'] = urls['views']
    if 'mega2_migrator' in urls:
        env['mega2-migrator'] = {'MEGA_DATABASE__DB_URL': urls['mega2_migrator']}
    if plan['mode'] == 'megaui':
        env['megaui-next']['DATABASE_URL'] = urls['megaui']
        if not plan['prebuilt']:
            env['website-db-init'] = {'DATABASE_URL': urls['migrator'], 'DATABASE_ADMIN_URL': urls['db_init_admin']}
    return env


def psql(url, db, sql, password=None):
    role, _, (host, port) = pg_parts(url)
    uri = urlsplit(url)
    settings = {'sslmode': 'PGSSLMODE', 'sslrootcert': 'PGSSLROOTCERT', 'sslcert': 'PGSSLCERT',
                'sslkey': 'PGSSLKEY', 'application_name': 'PGAPPNAME', 'channel_binding': 'PGCHANNELBINDING',
                'connect_timeout': 'PGCONNECT_TIMEOUT', 'target_session_attrs': 'PGTARGETSESSIONATTRS'}
    env = {'PATH': os.environ['PATH'], 'PGUSER': role, 'PGHOST': host, 'PGPORT': str(port), 'PGDATABASE': db,
           'PGPASSWORD': password or unquote(uri.password), 'PGPASSFILE': os.devnull,
           'PGCONNECT_TIMEOUT': '5', 'PGCLIENTENCODING': 'UTF8', 'LC_ALL': 'C'}
    env.update({settings[k]: v for k, v in _pg_query_params(uri.query)})
    return quiet(['psql', '-X', '-w', '-qAt', '-v', 'ON_ERROR_STOP=1'], sql + '\n', env)


def pg_read(url, db, sql, params=()):
    if params:
        names, = params
        if not names or any(not re.fullmatch('[a-zA-Z_][a-zA-Z_0-9.-]{0,62}', s) for s in names):
            raise Refusal('INVALID_DATABASE_NAME')
        if isinstance(sql, (list, tuple)):
            raise Refusal('PROBE_FAILED')
        sql = sql.replace('%s', 'ARRAY[' + ','.join("'" + s + "'" for s in names) + ']::name[]')
    prefix = "BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY; SET LOCAL lock_timeout='2s'; SET LOCAL search_path=pg_catalog,public; "
    if isinstance(sql, (list, tuple)):
        parts = []
        select_count = 0
        for stmt in sql:
            text = stmt.strip().rstrip(';')
            if text.startswith(('LOCK TABLE ', 'DO ')):
                parts.append(text)
            else:
                parts.append("SELECT COALESCE(json_agg(q),'[]') FROM (" + text + ") q")
                select_count += 1
        result = psql(url, db, prefix + '; '.join(parts) + '; ROLLBACK;')
        decoder = json.JSONDecoder()
        rows = []
        idx = 0
        end = len(result)
        while idx < end:
            while idx < end and result[idx] in ' \t\r\n':
                idx += 1
            if idx >= end:
                break
            try:
                value, idx = decoder.raw_decode(result, idx)
            except json.JSONDecodeError:
                raise Refusal('PROBE_FAILED') from None
            if idx < end and result[idx] not in ' \t\r\n':
                raise Refusal('PROBE_FAILED')
            rows.append(value)
        if len(rows) != select_count:
            raise Refusal('PROBE_FAILED')
        return rows
    if sql.startswith('LOCK TABLE '):
        psql(url, db, prefix + sql + '; ROLLBACK;')
        return []
    result = psql(url, db, prefix + "SELECT COALESCE(json_agg(q),'[]') FROM (" + sql + ") q; ROLLBACK;")
    return json.loads(result)


_RAW_PG_READ = pg_read


def pg_read_batch(url, db, queries):
    if not queries:
        return {}
    prefix = "BEGIN READ ONLY; SET LOCAL lock_timeout='2s'; SET LOCAL search_path=pg_catalog,public; "
    parts = [
        "'__dl85_batch__', true",
        *[
            "'" + checked(key).replace("'", "''") + "', "
            + "COALESCE((SELECT json_agg(q) FROM (" + sql + ") q),'[]'::json)"
            for key, sql in queries.items()
        ],
    ]
    batch_sql = prefix + "SELECT json_build_object(" + ", ".join(parts) + "); ROLLBACK;"
    doc = json.loads(psql(url, db, batch_sql))
    if not isinstance(doc, dict):
        raise Refusal('EXTERNAL_PG_CATALOG_UNREADABLE')
    return {key: doc.get(key) for key in queries}


def _probe_mega2_migrator(plan):
    if 'mega2_migrator' not in plan['urls']:
        return
    mig_url = plan['urls']['mega2_migrator']
    mig_db = pg_parts(mig_url)[1]
    if pg_read(mig_url, mig_db, 'SELECT current_database()') != [{'current_database': mig_db}]:
        raise Refusal('PROBE_FAILED')


def verify_external(values, *, needs_mega2_migration=False):
    plan = external_plan(values, values['deployment.mode'], needs_mega2_migration=needs_mega2_migration)

    def connect(url, sql):
        db = pg_parts(url)[1]
        return pg_read(url, db, sql) == [{'current_database': db}]

    def db_exists(admin_url, target_db):
        admin_db = pg_parts(admin_url)[1]
        rows = pg_read(admin_url, admin_db,
                       'SELECT datname FROM pg_database WHERE datname = ANY(%s)', ([target_db],))
        return bool(rows)

    try:
        admin_ok = connect(plan['urls']['admin'], 'SELECT current_database()') is True
    except Refusal as exc:
        if exc.code == 'PSQL_NOT_FOUND':
            raise
        admin_ok = False
    if not admin_ok:
        raise Refusal('EXTERNAL_PG_ADMIN_UNREACHABLE')

    if values.get('database.external_export_url'):
        try:
            export_ok = connect(plan['urls']['export'], 'SELECT current_database()') is True
        except Refusal as exc:
            if exc.code == 'PSQL_NOT_FOUND':
                raise
            export_ok = False
        if not export_ok:
            raise Refusal('EXTERNAL_PG_EXPORT_UNREACHABLE')

    web_exists = check_business(plan, connect, db_exists=db_exists)
    if plan['mode'] == 'megaui' and not plan['prebuilt'] and web_exists is True:
        if connect(plan['urls']['db_init_admin'], 'SELECT current_database()') is not True:
            raise Refusal('PROBE_FAILED')
        if connect(plan['urls']['migrator'], 'SELECT current_database()') is not True:
            raise Refusal('PROBE_FAILED')
    migrator_probed = False
    if needs_mega2_migration:
        _probe_mega2_migrator(plan)
        migrator_probed = True
    plan['migrator_probed'] = migrator_probed
    plan['web_exists'] = web_exists
    absent_dbs = []
    if web_exists is False and 'megaui' in plan['business']:
        absent_dbs = [plan['business']['megaui'][1]]
    precheck = external_preflight(values, values['deployment.mode'], pg_read, absent_dbs=absent_dbs)
    plan['absent_dbs'] = list(precheck['absent_dbs'])
    plan['website_managed_roles'] = list(precheck['managed_roles'])
    plan['website_controls'] = list(precheck['control_and_migrator_roles'])
    plan['website_inferred_owners'] = list(precheck.get('website_inferred_owners') or ())
    plan['website_owner_logins'] = dict(precheck.get('website_owner_logins') or {})
    plan['website_db_oid'] = precheck.get('website_db_oid')
    plan['website_allowed_connect'] = sorted(
        set(precheck['control_and_migrator_roles']) | set(precheck['managed_roles'])
    )
    plan['external_pg_lock_state'] = precheck['external_pg_lock_state']
    plan['role_precheck'] = precheck
    return plan


def _has_ambiguous_yaml_top_level(text):
    if re.search(r'(?m)^["\'][^"\']+["\']\s*:', text):
        return True
    if re.search(r'(?m)^\s*include\s*:', text) or re.search(r'(?m)^\s*services\s*:\s*\{', text):
        return True
    for raw_ln in text.splitlines():
        stripped_ln = _strip_yaml_comment(raw_ln)
        clean = stripped_ln.strip()
        if not clean or clean.startswith('#') or raw_ln[:1] in (' ', '\t'):
            continue
        if ':' in clean and not clean.startswith('- '):
            top_key = _unquote_yaml_key(clean.split(':', 1)[0])
            if top_key not in ('services', 'volumes', 'networks', 'name') and not top_key.startswith('x-'):
                return True
    return False


def _json_model_has_extends(doc):
    for svc in (doc.get('services') or {}).values():
        if isinstance(svc, dict) and 'extends' in svc and svc.get('extends') is not None:
            return True
    return False


def _json_model_has_relative_bind(doc):
    for svc in (doc.get('services') or {}).values():
        if not isinstance(svc, dict):
            continue
        for mount in svc.get('volumes') or []:
            if isinstance(mount, dict):
                if mount.get('type') == 'bind':
                    src = mount.get('source')
                    if isinstance(src, str) and src and not os.path.isabs(src):
                        return True
            elif isinstance(mount, str) and ':' in mount:
                src = mount.split(':', 2)[0]
                if ('/' in src or src.startswith('.')) and not os.path.isabs(src):
                    return True
    return False


def _parse_implicit_yaml_volumes(text):
    if re.search(r'(?im)\b(?:external|driver|driver_opts)\s*:|type\s*:\s*bind', text):
        return True, {}, []
    section = None
    svc_indent = None
    prop_indent = None
    current_svc = None
    svc_volumes_indent = None
    top_vols_indent = None
    svc_vols = {}
    top_vols = []
    skip_section = False
    try:
        for raw_ln in text.splitlines():
            clean = _strip_yaml_comment(raw_ln).strip()
            if not clean:
                continue
            if re.match(r'^["\']?(?:<<|extends)["\']?\s*:', clean):
                return True, {}, []
            indent = len(raw_ln) - len(raw_ln.lstrip(' \t'))
            if indent == 0 and not clean.startswith('-'):
                key = _unquote_yaml_key(clean.split(':', 1)[0]) if ':' in clean else ''
                svc_indent = None
                prop_indent = None
                current_svc = None
                svc_volumes_indent = None
                top_vols_indent = 0 if key == 'volumes' else None
                skip_section = key.startswith('x-')
                section = key
                after = clean.split(':', 1)[1].strip() if ':' in clean else ''
                if key == 'volumes':
                    if after and after not in ('{}', 'null', '~'):
                        return True, {}, []
                elif skip_section:
                    if after and not re.fullmatch(r'&[A-Za-z0-9_.-]+', after):
                        return True, {}, []
                elif re.search(r'(?:^|[\s\[{,])(?:&|\*)[A-Za-z0-9_.-]+', clean):
                    return True, {}, []
                continue
            if skip_section:
                if clean.startswith('-'):
                    return True, {}, []
                continue
            if top_vols_indent is not None:
                if re.search(r'(?:^|[\s\[{,])(?:&|\*)[A-Za-z0-9_.-]+', clean):
                    return True, {}, []
                if clean.startswith('-') or ':' not in clean:
                    return True, {}, []
                vkey, _, vrest = clean.partition(':')
                vname = _unquote_yaml_key(vkey.strip())
                if vname not in PROJECT_VOLUMES or vrest.strip() not in ('', '{}', 'null', '~'):
                    return True, {}, []
                if vname not in top_vols:
                    top_vols.append(vname)
                continue
            if section == 'services':
                if svc_volumes_indent is not None:
                    if re.search(r'(?:^|[\s\[{,])(?:&|\*)[A-Za-z0-9_.-]+', clean):
                        return True, {}, []
                    if indent <= svc_volumes_indent and not (clean.startswith('-') and indent == svc_volumes_indent):
                        svc_volumes_indent = None
                    else:
                        if not clean.startswith('- '):
                            return True, {}, []
                        item = _parse_yaml_scalar(clean[2:].strip())
                        if not isinstance(item, str) or ':' not in item:
                            return True, {}, []
                        if item.split(':', 1)[0] not in PROJECT_VOLUMES:
                            return True, {}, []
                        if current_svc:
                            svc_vols.setdefault(current_svc, []).append(item)
                        continue
                if svc_indent is None or indent <= svc_indent:
                    if re.search(r'(?:^|[\s\[{,])(?:&|\*)[A-Za-z0-9_.-]+', clean):
                        return True, {}, []
                    if clean.startswith('-') or ':' not in clean:
                        return True, {}, []
                    svc_key, _, svc_rest = clean.partition(':')
                    if svc_rest.strip():
                        return True, {}, []
                    svc_indent = indent
                    prop_indent = None
                    raw_svc = _unquote_yaml_key(svc_key.strip())
                    current_svc = raw_svc
                    continue
                if prop_indent is None:
                    prop_indent = indent
                if indent > prop_indent:
                    continue
                if ':' in clean and not clean.startswith('-'):
                    k, _, rest = clean.partition(':')
                    k_unq = _unquote_yaml_key(k.strip())
                    if k_unq == 'environment' and re.fullmatch(r'\*[A-Za-z0-9_.-]+', rest.strip()):
                        continue
                    if re.search(r'(?:^|[\s\[{,])(?:&|\*)[A-Za-z0-9_.-]+', clean):
                        return True, {}, []
                    if k_unq == 'profiles':
                        if not (
                            current_svc == 'mega2-snowflake-cutover'
                            and re.fullmatch(r'\[\s*["\']upgrade["\']\s*\]', rest.strip())
                        ):
                            return True, {}, []
                    if k_unq == 'volumes':
                        if rest.strip():
                            return True, {}, []
                        svc_volumes_indent = indent
                elif re.search(r'(?:^|[\s\[{,])(?:&|\*)[A-Za-z0-9_.-]+', clean):
                    return True, {}, []
            elif re.search(r'(?:^|[\s\[{,])(?:&|\*)[A-Za-z0-9_.-]+', clean):
                return True, {}, []
    except Refusal:
        return True, {}, []
    return False, svc_vols, top_vols


def _implicit_yaml_has_custom_volumes(text):
    has_custom, _svc_vols, _top_vols = _parse_implicit_yaml_volumes(text)
    return has_custom


def _has_external_compose_overrides(state):
    if not isinstance(state, dict):
        return False
    values = state.get('values') or {}
    override_keys = [
        k for k in values
        if k.startswith('images.')
        or k.startswith('ports.')
        or k in ('access.bind_ip', 'ssh.enabled', 'ssh.port', 'ssh.receive_pack')
    ]
    return any(_is_explicit_override(state, k) for k in override_keys)


def _service_is_active(model, service_name):
    from . import compose_gen, options_schema as schema

    svc_cfg = ((model or {}).get('services') or {}).get(service_name)
    if not isinstance(svc_cfg, dict):
        return False
    try:
        return compose_gen._compose_service_effective_replicas(svc_cfg, service_name=service_name) > 0
    except schema.ConfigError as exc:
        raise Refusal(exc.code, getattr(exc, 'message', None), getattr(exc, 'key', None)) from exc


def _has_non_upgrade_yaml_profiles(text):
    if not re.search(r'(?im)^\s*["\']?profiles["\']?\s*:', text):
        return False
    in_services = False
    svc_indent = None
    prop_indent = None
    cur_svc = None
    for raw_ln in text.splitlines():
        clean = _strip_yaml_comment(raw_ln).strip()
        if not clean:
            continue
        indent = len(raw_ln) - len(raw_ln.lstrip(' \t'))
        if indent == 0 and not clean.startswith('-'):
            key = _unquote_yaml_key(clean.split(':', 1)[0]) if ':' in clean else ''
            in_services = (key == 'services')
            svc_indent = None
            prop_indent = None
            cur_svc = None
            continue
        if not in_services:
            continue
        if svc_indent is None or indent <= svc_indent:
            if ':' in clean and not clean.startswith('-'):
                svc_indent = indent
                prop_indent = None
                cur_svc = _unquote_yaml_key(clean.split(':', 1)[0])
            continue
        if prop_indent is None:
            prop_indent = indent
        if indent > prop_indent:
            continue
        if ':' in clean and not clean.startswith('-'):
            k_raw, _, rest = clean.partition(':')
            if _unquote_yaml_key(k_raw.strip()) == 'profiles':
                if not (
                    cur_svc == 'mega2-snowflake-cutover'
                    and re.fullmatch(r'\[\s*["\']upgrade["\']\s*\]', rest.strip())
                ):
                    return True
    return False


def _inspect_external_compose_model(values, *, include_yaml_volumes=False, require_source=False,
                                    require_init_command=False, require_full=False):
    explicit = bool(values.get('compose.file'))
    source = _resolve_compose_source(values)
    if not source:
        if require_source:
            raise Refusal('PROBE_FAILED', 'Compose file does not exist.')
        return None
    src_path = Path(source)
    if not src_path.is_file():
        if explicit or require_source:
            raise Refusal('PROBE_FAILED', f'Compose file does not exist: {src_path}')
        return None
    text = read_regular_text(src_path)
    if text.lstrip().startswith('{'):
        try:
            doc = _parse_json_compose(text)
            has_interp = bool(re.search(r'(?<!\$)(?:\$\$)*\$(?:\{|[A-Za-z_])', text))
            has_rel_bind = bool(include_yaml_volumes and _json_model_has_relative_bind(doc))
            has_profiles = any(
                isinstance(spec, dict) and spec.get('profiles')
                for spec in (doc.get('services') or {}).values()
            )
            if (not doc.get('include') and not has_interp and not has_rel_bind
                    and not has_profiles and not _json_model_has_extends(doc)):
                return doc
        except Refusal:
            if not explicit and not require_source:
                return None
    else:
        ambiguous = _has_ambiguous_yaml_top_level(text)
        has_profiles = _has_non_upgrade_yaml_profiles(text)
        has_replica_keys = bool(
            re.search(r'(?im)^\s*["\']?(?:scale|deploy|replicas)["\']?\s*:', text)
        )
        has_custom_implicit, implicit_svc_vols, implicit_top_vols = (
            _parse_implicit_yaml_volumes(text)
            if (include_yaml_volumes and not explicit)
            else (False, {}, [])
        )
        needs_yaml_volumes = bool(
            include_yaml_volumes
            and (
                (explicit and re.search(r'(?im)^\s*(?:["\']?volumes["\']?\s*:|["\']?external["\']?\s*:)', text))
                or re.search(r'(?im)\bexternal\s*:|type\s*:\s*bind', text)
                or (not explicit and has_custom_implicit)
            )
        )
        try:
            declared_svcs, _ef, _ev = _parse_compose_layers(
                text, allow_base_defaults=True, preserve_service_aliases=True
            )
            invalid_svc_key = any(
                not isinstance(svc, str)
                or svc.startswith(('&', '*', '!'))
                or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', svc)
                for svc in declared_svcs
            )
            need_full_yaml_init = bool(require_init_command and 'website-db-init' in declared_svcs)
            has_yaml_entrypoint, yaml_entrypoint = (
                _extract_yaml_rustfs_init_entrypoint(text)
                if 'rustfs-init' in declared_svcs
                else (False, None)
            )
            need_full_yaml_entrypoint = bool(
                has_yaml_entrypoint and yaml_entrypoint is _AMBIGUOUS_YAML_ENTRYPOINT
            )
            if (not ambiguous and not has_profiles and not needs_yaml_volumes
                    and not invalid_svc_key and not need_full_yaml_init
                    and not need_full_yaml_entrypoint
                    and not require_full and not has_replica_keys):
                if include_yaml_volumes and not explicit:
                    out = {
                        'services': {
                            svc: ({'volumes': list(implicit_svc_vols[svc])} if implicit_svc_vols.get(svc) else {})
                            for svc in declared_svcs
                        }
                    }
                    if implicit_top_vols:
                        out['volumes'] = {vk: {} for vk in implicit_top_vols}
                else:
                    out = {'services': {svc: {} for svc in declared_svcs}}
                if has_yaml_entrypoint and 'rustfs-init' in out['services']:
                    out['services']['rustfs-init']['entrypoint'] = yaml_entrypoint
                return out
        except Refusal:
            if (not explicit and not require_source and not ambiguous
                    and not needs_yaml_volumes and not require_full
                    and not has_replica_keys and 'mega2-migrator' not in text):
                return None
    project = values.get('deployment.project_name') or 'mega2'
    return json.loads(quiet(['docker', 'compose', '-p', project, '-f', str(src_path), 'config', '--format', 'json']))


def _normalize_compose_volume_entry(entry):
    if isinstance(entry, dict):
        return dict(entry)
    if not isinstance(entry, str):
        return entry
    parts = entry.split(':')
    if len(parts) == 1:
        return {'type': 'volume', 'target': parts[0]}
    src, target = parts[0], parts[1]
    if not src:
        return {'type': 'volume', 'target': target}
    mtype = 'bind' if (src.startswith(('/', '.')) or '/' in src) else 'volume'
    return {'type': mtype, 'source': src, 'target': target}


def _inspect_external_dry_run_storage(root, values, *, verified=None, prepare_if_present=False, model=None, state=None):
    _validate_publish_tx_read_only(root)
    eff_mode = values.get('deployment.mode') or (verified or {}).get('mode') or 'storage-only'
    eff_prebuilt = (
        bool(values['database.external_prebuilt'])
        if 'database.external_prebuilt' in values
        else bool((verified or {}).get('prebuilt', False))
    )
    need_init_cmd = bool(eff_mode == 'megaui' and not eff_prebuilt)
    if model is None:
        model = _inspect_external_compose_model(
            values,
            include_yaml_volumes=True,
            require_source=True,
            require_init_command=need_init_cmd,
            require_full=_has_external_compose_overrides(state),
        )
    has_model_storage = False
    eff_model = None
    if model is not None:
        eff_model = copy.deepcopy(model)
        services = eff_model.get('services')
        if isinstance(services, dict):
            for svc_spec in services.values():
                if isinstance(svc_spec, dict) and isinstance(svc_spec.get('volumes'), list):
                    svc_spec['volumes'] = [_normalize_compose_volume_entry(item) for item in svc_spec['volumes']]
        configure_binds(eff_model, values)
        project = values.get('deployment.project_name') or 'mega2'
        excluded = _excluded_external_services(values)
        _validate_external_volume_ownership(project, eff_model, excluded_services=excluded)
        try:
            has_model_storage = inspect_model_storage(project, eff_model, values, excluded_services=excluded)
        except Refusal as exc:
            if exc.code == 'PROBE_FAILED' and not getattr(exc, 'message', None):
                raise Refusal(
                    'DOCKER_UNAVAILABLE',
                    'External --dry-run requires a reachable Docker daemon to inspect live volumes (docker volume ls).',
                ) from exc
            raise
        if state is not None:
            _apply_external_compose_overrides(state, eff_model, plan=verified, dry_run=True)
        from . import compose_gen
        try:
            compose_gen.validate_rustfs_init_entrypoint(eff_model)
        except compose_gen.ConfigError as exc:
            raise Refusal(exc.code, getattr(exc, 'message', None), getattr(exc, 'key', None)) from exc
        if has_model_storage and (
            not root.exists()
            or not verified
            or not _external_generation_complete(root, verified)
        ):
            prepare(root, values, True, 'postgres:5432', dry_run=True, verified=verified)
            if need_init_cmd:
                target = verified['business']['megaui'][1] if (verified and 'megaui' in (verified.get('business') or {})) else None
                compose_gen.validate_website_db_init_command(eff_model, target=target)
            return True
    if prepare_if_present and (
        root.exists()
        or root.is_symlink()
        or any(retained(values.get(k)) for k in EXTERNAL_ACTIVE_BIND_KEYS)
    ):
        prepare(root, values, False, 'postgres:5432', dry_run=True, verified=verified)
    if need_init_cmd and eff_model is not None:
        from . import compose_gen
        target = verified['business']['megaui'][1] if (verified and 'megaui' in (verified.get('business') or {})) else None
        compose_gen.validate_website_db_init_command(eff_model, target=target)
    return has_model_storage


def _compose_has_mega2_migrator(values):
    model = _inspect_external_compose_model(values)
    return _service_is_active(model, 'mega2-migrator')


def _validate_external_mode_compose(values, *, plan=None, require_source=False, include_yaml_volumes=False, model=None, state=None):
    eff_mode = values.get('deployment.mode') or (plan or {}).get('mode') or 'storage-only'
    eff_prebuilt = (
        bool(values['database.external_prebuilt'])
        if 'database.external_prebuilt' in values
        else bool((plan or {}).get('prebuilt', False))
    )
    if model is None:
        if 'deployment.mode' not in values and not values.get('compose.file'):
            return None
        model = _inspect_external_compose_model(
            values,
            include_yaml_volumes=include_yaml_volumes,
            require_source=require_source,
            require_init_command=bool(eff_mode == 'megaui' and not eff_prebuilt),
            require_full=_has_external_compose_overrides(state),
        )
    if model is None:
        return None
    from . import compose_gen, options_schema as schema
    try:
        compose_gen.validate_mode_services(
            model,
            eff_mode,
            external=True,
            prebuilt=eff_prebuilt,
        )
        compose_gen.validate_rustfs_init_entrypoint(model)
    except schema.ConfigError as exc:
        raise Refusal(exc.code, getattr(exc, 'message', None), getattr(exc, 'key', None)) from exc
    return model


def _validate_external_mode_scope(values):
    if values.get('access.scope') == 'external':
        raise Refusal(
            'UNSUPPORTED_EXTERNAL_OVERRIDE',
            'access.scope=external is not supported with database.mode=external non-interactive install.',
        )


def _verify_external_with_migrator(values, *, needs_mega2_migration=None):
    needs_mig = _compose_has_mega2_migrator(values) if needs_mega2_migration is None else bool(needs_mega2_migration)
    return verify_external(values, needs_mega2_migration=needs_mig)


def _external_generation_complete(root, plan):
    root = Path(root)
    doc = _read_generation(root)
    if doc is None or doc.get('complete') is not True:
        return False
    files = doc.get('files')
    if not isinstance(files, list) or not files or not all(isinstance(item, str) for item in files):
        return False
    for fname in files:
        fpath = root / fname
        if not (fpath.exists() or fpath.is_symlink()):
            return False
    megaui_file_names = {f'{name}.env' for name in MEGAUI_SERVICES}
    has_web_env = (
        any((root / fname).exists() or (root / fname).is_symlink() for fname in megaui_file_names)
        or any(fname in megaui_file_names for fname in files)
    )
    expected = {'rustfs', 'rustfs-init', 'mega2'}
    if plan['mode'] == 'megaui' and has_web_env:
        expected.update(('megaui-next', 'megaui-collab'))
        if not plan['prebuilt'] and doc.get('prebuilt') is not True:
            expected.add('website-db-init')
    for name in expected:
        path = root / f'{name}.env'
        if not (path.exists() or path.is_symlink()):
            return False
    saved = saved_values(root, validate_dsns=False)
    if set(required('storage-only', False)) - saved.keys():
        return False
    if plan['mode'] == 'megaui' and has_web_env and (set(required('megaui', False)) - saved.keys()):
        return False
    return True


def _recover_managed_external_otp_key(root, *, plan=None):
    """Validate and reuse managed megaui-next.env OTP key when private key file is absent on external rerun."""
    from . import options_schema as schema

    root = Path(root)
    if not root.exists():
        return None
    private_root(root, create=False)
    compose_path = root / 'deploy-local.compose.yml'
    web_env_path = root / 'megaui-next.env'
    if not (os.path.lexists(compose_path) and os.path.lexists(web_env_path)):
        return None
    doc = _read_generation(root)
    if not isinstance(doc, dict) or doc.get('complete') is not True:
        return None
    if plan is not None:
        if not _external_generation_complete(root, plan):
            return None
    else:
        files = doc.get('files')
        if not isinstance(files, list) or not files or not all(isinstance(fn, str) and os.path.lexists(root / fn) for fn in files):
            return None
        if 'megaui-next.env' not in files:
            return None
    _assert_safe_path(compose_path)
    read_regular_bytes(compose_path)
    env_map = read_env(web_env_path)
    if 'ENTERPRISE_OTP_HMAC_KEY' not in env_map:
        return None
    try:
        return schema._dl28_assert_otp_key(env_map['ENTERPRISE_OTP_HMAC_KEY'])
    except schema.ConfigError as exc:
        raise Refusal(exc.code, getattr(exc, 'message', None), getattr(exc, 'key', None)) from exc


def _same_pg_target_identity(old_dsn, new_dsn):
    old_role, old_db, old_addr = pg_parts(old_dsn)
    new_role, new_db, new_addr = pg_parts(new_dsn)
    return (old_role, old_db, old_addr) == (new_role, new_db, new_addr)


def _valid_pending_website_init(root, plan):
    pending_path = Path(root) / WEBSITE_INIT_PENDING
    if not (pending_path.exists() or pending_path.is_symlink()):
        return False
    try:
        doc = json.loads(read_private(pending_path))
    except ValueError as exc:
        raise Refusal('UNMANAGED_VOLUME') from exc
    if not isinstance(doc, dict):
        raise Refusal('UNMANAGED_VOLUME')
    if plan.get('mode') != 'megaui' or plan.get('prebuilt'):
        return False
    if doc.get('version') != 1 or doc.get('mode') != 'megaui' or doc.get('prebuilt') is not False:
        return False
    migrator_url = (plan.get('urls') or {}).get('migrator')
    if not migrator_url or 'megaui' not in (plan.get('business') or {}):
        return False
    return (
        doc.get('business_megaui') == list(plan['business']['megaui'])
        and doc.get('migrator_role') == (plan.get('roles') or {}).get('migrator')
        and doc.get('admin_role') == (plan.get('roles') or {}).get('db_init_admin')
        and doc.get('cluster') == list(pg_parts(migrator_url)[2])
    )


def prepare_external(root, values, existing, dry_run, verified=None):
    root = Path(root)
    if (root / 'postgres.env').exists() or _has_pending_wal(root):
        raise Refusal('EXTERNAL_PG_STATE_CONFLICT')
    if dry_run:
        _validate_publish_tx_read_only(root)
    plan = verified or verify_external(values)
    _validate_external_mode_compose(values, plan=plan)
    saved = saved_values(root, validate_dsns=False)
    tx_path = root / FIRST_PUBLISH_TX
    resuming_tx = False
    if tx_path.exists() or tx_path.is_symlink():
        if existing:
            raise Refusal('UNMANAGED_VOLUME')
        try:
            tx = json.loads(read_private(tx_path))
        except ValueError as exc:
            raise Refusal('UNMANAGED_VOLUME') from exc
        tx_services = tx.get('services') if isinstance(tx, dict) else None
        disk_services = {path.stem for path in root.glob('*.env') if path.name in MANAGED_ENV_FILENAMES}
        tx_biz = tx.get('business') if isinstance(tx, dict) else None
        expected_biz = {k: list(v) for k, v in plan['business'].items()}
        if (not isinstance(tx_services, list) or tx.get('mode') != plan['mode']
                or not (disk_services <= set(tx_services))
                or (tx_biz is not None and tx_biz != expected_biz)):
            raise Refusal('UNMANAGED_VOLUME')
        resuming_tx = True
    gen_doc = _read_generation(root) if root.exists() else None
    has_managed_env = any((root / fn).exists() or (root / fn).is_symlink() for fn in MANAGED_ENV_FILENAMES)
    has_state = bool(existing or saved or has_managed_env or gen_doc is not None)
    if has_state and not resuming_tx:
        if not _external_generation_complete(root, plan):
            raise Refusal('UNMANAGED_VOLUME')
    is_committed_gen = bool(
        isinstance(gen_doc, dict)
        and gen_doc.get('complete') is True
        and os.path.lexists(root / 'deploy-local.compose.yml')
    )
    pending_web_init = (
        _valid_pending_website_init(root, plan)
        if (has_state and (not resuming_tx or is_committed_gen))
        else False
    )
    web_secret_opts = set(WEB_SECRETS.values())
    for key in saved:
        if key in web_secret_opts:
            continue
        if values.get(key) not in (None, saved[key]):
            raise Refusal('ROTATION_REQUIRED')
    merged_values = dict(values)
    for key, val in saved.items():
        if key in web_secret_opts and values.get(key) not in (None, ''):
            continue
        merged_values[key] = val
    env = external_env(plan, merged_values)
    for service, fields in env.items():
        path = root / (service + '.env')
        if path.exists():
            disk = read_env(path)
            for key in DB_KEYS.intersection(fields):
                if key not in disk:
                    if has_state and not resuming_tx and key != 'MEGA_DATABASE__VIEWS_URL':
                        raise Refusal('UNMANAGED_VOLUME')
                elif fields[key] != disk[key]:
                    if not (
                        pending_web_init
                        and service in ('website-db-init', 'megaui-next')
                        and key == 'DATABASE_URL'
                        and _same_pg_target_identity(disk[key], fields[key])
                    ):
                        raise Refusal('ROTATION_REQUIRED')
        elif has_state and not resuming_tx and service == 'mega2':
            raise Refusal('UNMANAGED_VOLUME')
    if not dry_run:
        if (not saved and not any(root.glob('*.env'))) or resuming_tx:
            private_root(root, create=True)
            _write_atomic_raw(
                tx_path,
                json.dumps(
                    {
                        'mode': plan['mode'],
                        'services': sorted(env),
                        'business': {k: list(v) for k, v in plan['business'].items()},
                    },
                    sort_keys=True,
                ),
            )
        try:
            retire = (MANAGED_ENV_SERVICES | {'mega2-migrator'}) - set(env)
            publish(
                root,
                env,
                retire=retire,
                prebuilt=bool(plan['mode'] == 'megaui' and plan['prebuilt']),
                database_mode='external',
            )
        except BaseException:
            if tx_path.exists() and not any(root.glob('*.env')):
                tx_path.unlink(missing_ok=True)
            raise
        if tx_path.exists():
            tx_path.unlink()
            sync_dir(root)
    return env


def _pg_rule_matches(rule, client_ip, db='mega2', user='mega2'):
    if not isinstance(rule, dict):
        return 'indeterminate'
    rtype = rule.get('type')
    if rtype == 'local':
        return 'no_match'
    if rtype != 'host':
        return 'indeterminate'
    dbs = rule.get('database')
    users = rule.get('user_name')
    if not isinstance(dbs, list) or not isinstance(users, list):
        return 'indeterminate'
    if 'all' not in dbs and db not in dbs and 'sameuser' not in dbs:
        if any(isinstance(item, str) and (item == 'samerole' or item.startswith(('@', '+'))) for item in dbs):
            return 'indeterminate'
        return 'no_match'
    if 'all' not in users and user not in users:
        if any(isinstance(item, str) and item.startswith(('@', '+')) for item in users):
            return 'indeterminate'
        return 'no_match'
    addr = rule.get('address') or ''
    netmask = rule.get('netmask') or ''
    if addr == 'all':
        return 'match'
    if addr in ('samehost', 'samenet') or not addr:
        return 'indeterminate'
    try:
        if '/' in addr:
            net = ipaddress.ip_network(addr, strict=False)
        elif netmask:
            if ':' in addr and ':' in netmask:
                mask_int = int(ipaddress.IPv6Address(netmask))
                prefix = bin(mask_int).count('1')
                if mask_int != ((1 << 128) - (1 << (128 - prefix))):
                    return 'indeterminate'
                net = ipaddress.ip_network(f'{addr}/{prefix}', strict=False)
            else:
                net = ipaddress.ip_network(f'{addr}/{netmask}', strict=False)
        else:
            net = ipaddress.ip_network(addr, strict=False)
    except ValueError:
        return 'indeterminate'
    return 'match' if client_ip in net else 'no_match'


def _resolve_host_pgdata_path(src_real, target_norm, pgdata_norm):
    rel = posixpath.relpath(posixpath.normpath(pgdata_norm), posixpath.normpath(target_norm))
    if rel == '.':
        return src_real
    if rel.startswith('..'):
        return None
    return os.path.realpath(os.path.join(src_real, *rel.split('/')))


def _verify_container_pg_storage(cid, expected_storage):
    try:
        env_list = json.loads(quiet(['docker', 'inspect', '--format', '{{json .Config.Env}}', cid]))
        mounts = json.loads(quiet(['docker', 'inspect', '--format', '{{json .Mounts}}', cid]))
    except json.JSONDecodeError as exc:
        raise Refusal('PROBE_FAILED') from exc
    if not isinstance(env_list, list) or not isinstance(mounts, list):
        raise Refusal('CREDENTIAL_CONFLICT')
    has_pgdata_env = any(isinstance(item, str) and item.startswith('PGDATA=') for item in env_list)
    image_str = ''
    if not has_pgdata_env:
        image_str = quiet(['docker', 'inspect', '--format', '{{.Config.Image}}', cid]).strip()
    actual_svc = {'environment': env_list, 'image': image_str}
    actual_pgdata, actual_explicit = _normalize_pgdata_env(actual_svc)
    actual_known = _pgdata_path_known(actual_svc)
    exp_pgdata = expected_storage.get('pgdata')
    if exp_pgdata:
        if (expected_storage.get('pgdata_explicit') or actual_explicit or image_str) and (
            not actual_known or actual_pgdata != exp_pgdata
        ):
            raise Refusal('CREDENTIAL_CONFLICT')
    elif not actual_known and image_str:
        raise Refusal('CREDENTIAL_CONFLICT')
    norm_mounts = [
        {'type': m.get('Type'), 'source': m.get('Source'), 'target': m.get('Destination')}
        for m in mounts if isinstance(m, dict)
    ]
    _best_len, best_mounts = _best_pgdata_mounts(norm_mounts, actual_pgdata)
    if len(best_mounts) != 1:
        raise Refusal('CREDENTIAL_CONFLICT')
    mtype, msrc, mdest = best_mounts[0]
    if mtype != 'bind' or not isinstance(msrc, str) or not msrc:
        raise Refusal('CREDENTIAL_CONFLICT')
    exp_source = expected_storage.get('source')
    exp_target = expected_storage.get('target')
    if not exp_source:
        raise Refusal('CREDENTIAL_CONFLICT')
    actual_src_real = os.path.realpath(os.path.abspath(msrc))
    exp_src_real = os.path.realpath(os.path.abspath(exp_source))
    if exp_target:
        actual_host_pg = _resolve_host_pgdata_path(actual_src_real, mdest, actual_pgdata)
        exp_host_pg = _resolve_host_pgdata_path(exp_src_real, exp_target, exp_pgdata or actual_pgdata)
        if exp_host_pg is None or (
            actual_host_pg != exp_host_pg
            and not (
                not actual_known
                and not image_str
                and actual_src_real == exp_src_real
                and posixpath.normpath(mdest) == posixpath.normpath(exp_target)
            )
        ):
            raise Refusal('CREDENTIAL_CONFLICT')
    elif actual_src_real != exp_src_real:
        raise Refusal('CREDENTIAL_CONFLICT')
    if exp_pgdata is None and actual_known:
        if not _retained_pgdata_subdir(actual_src_real, mdest, actual_pgdata, True, pgdata_known=True):
            raise Refusal('CREDENTIAL_CONFLICT')
        _PG_STORAGE_TLS.resolved_pgdata = actual_pgdata


def _verify_container_pg_endpoint(cid, expected_host_endpoint):
    try:
        ports_map = json.loads(quiet(['docker', 'inspect', '--format', '{{json .NetworkSettings.Ports}}', cid]))
    except json.JSONDecodeError as exc:
        raise Refusal('PROBE_FAILED') from exc
    if not isinstance(ports_map, dict):
        raise Refusal('CREDENTIAL_CONFLICT')
    matched_ports = set()
    for port_key, bindings in ports_map.items():
        if not isinstance(port_key, str) or not port_key.lower().endswith('/tcp'):
            continue
        target_str = port_key[:-4]
        if not target_str.isdecimal():
            continue
        target_port = int(target_str)
        if not (1 <= target_port <= 65535) or not isinstance(bindings, list):
            continue
        live_addrs = []
        for item in bindings:
            if not isinstance(item, dict):
                continue
            hip = item.get('HostIp')
            hport = item.get('HostPort')
            if not isinstance(hip, str) or not hip.strip():
                continue
            if isinstance(hport, str):
                port_str = hport.strip()
            elif isinstance(hport, int) and not isinstance(hport, bool) and hport > 0:
                port_str = str(hport)
            else:
                continue
            if not port_str:
                continue
            hip = hip.strip()
            if ':' in hip and not (hip.startswith('[') and hip.endswith(']')):
                live_addrs.append(f'[{hip}]:{port_str}')
            else:
                live_addrs.append(f'{hip}:{port_str}')
        if live_addrs and _host_endpoints_compatible(expected_host_endpoint, live_addrs):
            matched_ports.add(target_port)
    if len(matched_ports) != 1:
        raise Refusal('CREDENTIAL_CONFLICT')
    return next(iter(matched_ports))


def local_pg(project, password, sql, db='mega2'):
    if db not in ('mega2', 'megaui', 'postgres'):
        raise Refusal('INVALID_DATABASE')
    ids = [line.strip() for line in quiet(['docker', 'ps', '-q', '--filter', 'label=com.docker.compose.project=' + project,
                                          '--filter', 'label=com.docker.compose.service=postgres']).splitlines() if line.strip()]
    if len(ids) != 1:
        raise Refusal('PROBE_FAILED')
    require_one = ids[0]
    expected_storage = getattr(_PG_STORAGE_TLS, 'expected', None)
    if expected_storage is not None:
        _verify_container_pg_storage(require_one, expected_storage)
    expected_endpoint = getattr(_PG_STORAGE_TLS, 'expected_endpoint', None)
    pg_port = getattr(_PG_STORAGE_TLS, 'pg_port', None)
    if expected_endpoint is not None:
        verified_port = _verify_container_pg_endpoint(require_one, expected_endpoint)
        if pg_port is None:
            pg_port = verified_port
        elif pg_port != verified_port:
            raise Refusal('CREDENTIAL_CONFLICT')
    port_arg = ''
    if pg_port is not None:
        if not isinstance(pg_port, int) or isinstance(pg_port, bool) or not (1 <= pg_port <= 65535):
            raise Refusal('INVALID_PG_ADDRESS')
        port_arg = f' -p {pg_port}'
    script = (
        'unset PGHOST PGHOSTADDR PGPORT PGDATABASE PGUSER PGPASSFILE PGSERVICE PGSERVICEFILE PGOPTIONS PGSSLMODE || true; '
        'IFS= read -r PGPASSWORD; export PGPASSWORD; export LC_ALL=C; '
        'PG_HOST=; '
        'for ip in $(hostname -i 2>/dev/null || awk -v h="$(hostname)" \'$2==h{print $1}\' /etc/hosts 2>/dev/null); do '
        'case "$ip" in 127.*|::1|fe80:*|"") ;; *) PG_HOST=$ip; break ;; esac; '
        'done; '
        '[ -n "$PG_HOST" ] || exit 1; '
        'export PGHOSTADDR="$PG_HOST"; '
        f'exec psql -X -w -qAt -F "|" -v ON_ERROR_STOP=1 -h "$PG_HOST"{port_arg} -U mega2 -d {db}'
    )
    command = ['docker', 'exec', '-i', require_one, '/bin/sh', '-ec', script]
    return quiet(command, checked(password) + '\n' + sql + '\n')


def _verify_pg_auth(project, password):
    try:
        raw_pg = local_pg(project, password, PG_AUTH_SQL).strip()
    except Refusal as exc:
        if exc.code in ('PROBE_FAILED', 'AUTH_REJECTED'):
            return False
        raise
    parts = raw_pg.split('|', 3)
    if len(parts) != 4 or parts[0] != 'ok' or not parts[1]:
        return False
    system_user = parts[3].strip()
    auth_method_used, sep, auth_ident = system_user.partition(':')
    if not sep or auth_method_used not in ('scram-sha-256', 'md5', 'password') or auth_ident != 'mega2':
        return False
    try:
        client_ip = ipaddress.ip_address(parts[1])
        rules = json.loads(parts[2])
    except (ValueError, json.JSONDecodeError):
        return False
    if client_ip.is_loopback or not isinstance(rules, list):
        return False
    matched_method = None
    for rule in sorted(rules, key=lambda r: r.get('rule_number', 0) if isinstance(r, dict) else 0):
        verdict = _pg_rule_matches(rule, client_ip)
        if verdict == 'indeterminate':
            return False
        if verdict == 'match':
            matched_method = rule.get('auth_method')
            break
    return matched_method in ('scram-sha-256', 'md5', 'password') and auth_method_used == matched_method


def _rustfs_endpoint_from_env(current):
    raw_addr = current.get('RUSTFS_ADDRESS') or '0.0.0.0:9000'
    port = raw_addr.rsplit(':', 1)[-1] if ':' in raw_addr else '9000'
    if not port.isdecimal():
        port = '9000'
    return f'http://rustfs:{port}'


def _verify_test_account_http_token(project, pg_password, username, http_token):
    schema_sql = (
        "BEGIN READ ONLY; "
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'access_token'; "
        "ROLLBACK;"
    )
    try:
        raw_cols = local_pg(project, pg_password, schema_sql, db='mega2')
    except Refusal as exc:
        if exc.code in ('PROBE_FAILED', 'AUTH_REJECTED'):
            return False
        raise
    cols = {line.strip() for line in raw_cols.splitlines() if line.strip()}
    if not {'username', 'token'}.issubset(cols):
        return False
    expiry_clause = " AND (expires_at IS NULL OR expires_at > (NOW() AT TIME ZONE 'UTC'))" if 'expires_at' in cols else ''
    nonce = secrets.token_bytes(16)
    nonce_b64 = base64.b64encode(nonce).decode('ascii')
    token_digest = hashlib.sha256(nonce + http_token.encode('utf-8')).hexdigest()
    user_b64 = base64.b64encode(username.encode('utf-8')).decode('ascii')
    token_sql = (
        "BEGIN READ ONLY; "
        "WITH matched AS ("
        "SELECT DISTINCT username FROM \"access_token\" "
        f"WHERE username IS NOT NULL AND token IS NOT NULL{expiry_clause} "
        f"AND encode(sha256(decode('{nonce_b64}', 'base64') || convert_to(token, 'UTF8')), 'hex') = '{token_digest}' "
        "LIMIT 2"
        ") "
        f"SELECT count(*) FILTER (WHERE username = convert_from(decode('{user_b64}', 'base64'), 'UTF8')), "
        f"count(*) FILTER (WHERE username <> convert_from(decode('{user_b64}', 'base64'), 'UTF8')) "
        "FROM matched; "
        "ROLLBACK;"
    )
    try:
        rows = [line.strip() for line in local_pg(project, pg_password, token_sql, db='mega2').splitlines() if line.strip()]
    except Refusal as exc:
        if exc.code in ('PROBE_FAILED', 'AUTH_REJECTED'):
            return False
        raise
    if len(rows) != 1:
        return False
    parts = rows[0].split('|')
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return False
    return int(parts[0]) == 1 and int(parts[1]) == 0


def _verify_test_account_password(project, pg_password, email, candidate_password, expected_username=None):
    schema_sql = (
        "BEGIN READ ONLY; "
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name IN ('user', 'account'); "
        "ROLLBACK;"
    )
    try:
        raw_cols = local_pg(project, pg_password, schema_sql, db='megaui')
    except Refusal as exc:
        if exc.code in ('PROBE_FAILED', 'AUTH_REJECTED'):
            return False
        raise
    table_cols = {}
    for line in raw_cols.splitlines():
        parts = line.strip().split('|')
        if len(parts) == 2:
            table_cols.setdefault(parts[0], set()).add(parts[1])
    user_cols = table_cols.get('user', set())
    acct_cols = table_cols.get('account', set())
    if not {'id', 'email', 'name'}.issubset(user_cols) or 'password' not in acct_cols:
        return False
    if {'user_id', 'provider_id'}.issubset(acct_cols):
        ucol, pcol = 'user_id', 'provider_id'
    elif {'userId', 'providerId'}.issubset(acct_cols):
        ucol, pcol = 'userId', 'providerId'
    else:
        return False
    email_b64 = base64.b64encode(email.encode('utf-8')).decode('ascii')
    banned_clause = " AND (u.banned IS NULL OR u.banned IS NOT TRUE)" if 'banned' in user_cols else ''
    hash_sql = (
        "BEGIN READ ONLY; "
        "SELECT a.password, replace(encode(convert_to(COALESCE(u.name, ''), 'UTF8'), 'base64'), E'\\n', '') "
        f"FROM \"account\" a JOIN \"user\" u ON a.\"{ucol}\" = u.id "
        f"WHERE lower(u.email) = lower(convert_from(decode('{email_b64}', 'base64'), 'UTF8')) "
        f"AND a.\"{pcol}\" = 'credential' AND a.password IS NOT NULL{banned_clause}; "
        "ROLLBACK;"
    )
    try:
        rows = [line.strip() for line in local_pg(project, pg_password, hash_sql, db='megaui').splitlines() if line.strip()]
    except Refusal as exc:
        if exc.code in ('PROBE_FAILED', 'AUTH_REJECTED'):
            return False
        raise
    if len(rows) != 1:
        return False
    parts = rows[0].split('|')
    if len(parts) != 2:
        return False
    stored, name_b64 = parts
    try:
        raw_name = base64.b64decode(name_b64.encode('ascii'), validate=True).decode('utf-8')
    except (ValueError, UnicodeDecodeError):
        return False
    derived_username = raw_name if raw_name.strip() else email.split('@', 1)[0].strip()
    if not derived_username.strip():
        return False
    if expected_username is not None and derived_username != expected_username:
        return False
    match = re.fullmatch(r'([0-9a-f]{32}):([0-9a-f]{128})', stored)
    if not match:
        return False
    salt_hex, key_hex = match.groups()
    dk = hashlib.scrypt(
        unicodedata.normalize('NFKC', candidate_password).encode('utf-8'),
        salt=salt_hex.encode('utf-8'),
        n=16384,
        r=16,
        p=1,
        maxmem=64 * 1024 * 1024,
        dklen=64,
    )
    return hmac.compare_digest(dk.hex(), key_hex)


def _compose_pg_expected_ports(compose_path):
    if compose_path is None or not (compose_path.exists() and not compose_path.is_symlink()):
        return None
    try:
        raw = read_regular_text(compose_path)
    except Refusal:
        return None
    if not raw.lstrip().startswith('{'):
        return None
    try:
        doc = _parse_json_compose(raw)
        ports = {p for _ip, p in _extract_postgres_published_ports(doc)}
    except Refusal:
        return None
    return ports if ports else None


def local_pg_address(values, root=None):
    """Derive the local PostgreSQL host:port endpoint for the resolved platform."""
    if (values or {}).get('deployment.platform') != 'linux':
        return 'postgres:5432'
    port = int((values or {}).get('ports.postgres') or 15433)
    return f'127.0.0.1:{port}'


def _runtime_dsn_matches(value, password, *, database, address=None, published_ports=None):
    if not value:
        return False
    if address is not None:
        return local_dsn_matches(value, password, address=address, database=database)
    uri = urlsplit(checked(value))
    if uri.hostname == 'postgres':
        return local_dsn_matches(value, password, database=database, expected_ports={5432})
    ports = published_ports if published_ports else {5432}
    return local_dsn_matches(value, password, database=database, expected_ports=ports)


def live_probe(project, values, *, read_only, root=None, address=None, allow_stopped_app=False):
    if not read_only or PG not in values or not _verify_pg_auth(project, values[PG]):
        return False
    published_ports = _compose_pg_expected_ports(Path(root) / 'deploy-local.compose.yml') if (root is not None and address is None) else None
    services = ['rustfs', 'rustfs-init', 'mega2']
    if AUTH in values:
        services.extend(('megaui-next', 'megaui-collab'))
    rustfs_endpoint = 'http://rustfs:9000'
    mega2_cid = None
    for name in services:
        fields = {key: values[field] for key, field in BINDINGS[name].items() if field in values}
        if not fields and name != 'rustfs-init':
            continue
        cids = [line.strip() for line in quiet(['docker', 'ps', '-q', '--filter', 'label=com.docker.compose.project=' + project,
                                               '--filter', 'label=com.docker.compose.service=' + name]).splitlines() if line.strip()]
        if len(cids) > 1:
            return False
        if len(cids) == 0:
            if allow_stopped_app and name in ('mega2', 'megaui-next', 'megaui-collab'):
                continue
            if name == 'mega2':
                try:
                    cids = [line.strip() for line in quiet([
                        'docker', 'ps', '-aq',
                        '--filter', 'label=com.docker.compose.project=' + project,
                        '--filter', 'label=com.docker.compose.service=' + name,
                        '--filter', 'status=exited',
                    ]).splitlines() if line.strip()]
                except Refusal:
                    cids = []
                if len(cids) != 1:
                    return False
            else:
                return False
        cid = cids[0]
        try:
            entries = json.loads(quiet(['docker', 'inspect', '--format', '{{json .Config.Env}}', cid]))
        except (Refusal, json.JSONDecodeError):
            return False
        if not isinstance(entries, list) or any(not isinstance(item, str) or '=' not in item for item in entries):
            return False
        current = dict(item.split('=', 1) for item in entries)
        if len(current) != len(entries):
            return False
        if name == 'rustfs':
            if any(current.get(k) != v for k, v in fields.items()):
                return False
            rustfs_endpoint = _rustfs_endpoint_from_env(current)
            continue
        if name == 'rustfs-init':
            for k, v in fields.items():
                if k in current and current.get(k) != v:
                    return False
            rc_script = (
                'IFS= read -r RK_ACCESS; IFS= read -r RK_SECRET; '
                'TMP_RC=$(mktemp -d) || exit 1; '
                'trap \'rm -rf "$TMP_RC"\' EXIT; '
                'export HOME="$TMP_RC" XDG_CONFIG_HOME="$TMP_RC"; '
                '/usr/bin/rc alias set dlprobe "$1" "$RK_ACCESS" "$RK_SECRET" >/dev/null && '
                '/usr/bin/rc ls dlprobe/mega2 >/dev/null'
            )
            try:
                quiet(['docker', 'exec', '-i', cid, '/bin/sh', '-ec', rc_script, 'dlprobe', rustfs_endpoint],
                      checked(values[ACCESS]) + '\n' + checked(values[S3]) + '\n')
            except Refusal as exc:
                if exc.code in ('PROBE_FAILED', 'AUTH_REJECTED'):
                    return False
                raise
            continue
        if any(current.get(k) != v for k, v in fields.items()):
            return False
        if name == 'mega2':
            mega2_cid = cid
            if not _runtime_dsn_matches(current.get('MEGA_DATABASE__DB_URL'), values[PG],
                                        database='mega2', address=address, published_ports=published_ports):
                return False
            if 'MEGA_DATABASE__VIEWS_URL' in current and not _runtime_dsn_matches(
                current.get('MEGA_DATABASE__VIEWS_URL'), values[PG],
                database='mega2', address=address, published_ports=published_ports
            ):
                return False
            # MegaUI also has nginx gateway labels, but no Git token profile.
            saved_gateway = AUTH not in values and root is not None and _safe_compose_requires_push_token(root)
            token_auth = current.get('MEGA_GIT__PUSH_AUTH') == 'token'
            gateway_profile = current.get('MEGA_PROFILE') == 'gateway'
            if saved_gateway or token_auth or gateway_profile:
                if not (token_auth and gateway_profile and values.get('secrets.push_token')):
                    return False
                try:
                    mounts = json.loads(quiet(['docker', 'inspect', '--format', '{{json .Mounts}}', cid]))
                except (Refusal, json.JSONDecodeError):
                    return False
                if not isinstance(mounts, list):
                    return False
                profile_path = '/etc/mega2/config.gateway.toml'
                token_path = '/run/secrets/mega2-push-token'
                destinations = [m.get('Destination') for m in mounts if isinstance(m, dict)]
                exact_files = destinations.count(profile_path) == 1 and destinations.count(token_path) == 1
                private_dirs = destinations.count('/etc/mega2') == 1 and destinations.count('/run/secrets') == 1
                if not (exact_files or private_dirs):
                    return False
                try:
                    profile = quiet(['docker', 'exec', cid, 'cat', profile_path])
                    # Match the installer-generated profile, not an arbitrary reference in a comment.
                    if profile.strip() != '[[git.push_tokens]]\nname = "installer"\ntoken = "${file:/run/secrets/mega2-push-token}"':
                        return False
                    token_val = quiet(['docker', 'exec', cid, 'cat', token_path]).removesuffix('\n')
                except Refusal as exc:
                    if exc.code in ('PROBE_FAILED', 'AUTH_REJECTED'):
                        return False
                    raise
                if token_val != values['secrets.push_token']:
                    return False
        elif name == 'megaui-next':
            if not _runtime_dsn_matches(current.get('DATABASE_URL'), values[PG],
                                        database='megaui', address=address, published_ports=published_ports):
                return False
    if AUTH in values and (
        'test.password' in values
        or 'test.http_token' in values
        or (root is not None and ((Path(root) / 'test-account.json').exists() or (Path(root) / 'test-account.json').is_symlink()))
    ):
        if root is None:
            return False
        ta_path = Path(root) / 'test-account.json'
        if not (ta_path.exists() or ta_path.is_symlink()):
            return False
        try:
            ta_doc = _json_loads_unique(read_private(ta_path))
        except Refusal as exc:
            if exc.code == 'CREDENTIAL_CONFLICT':
                raise
            return False
        except json.JSONDecodeError:
            return False
        if not isinstance(ta_doc, dict):
            return False
        username = ta_doc.get('username')
        email = ta_doc.get('email')
        password = ta_doc.get('password')
        http_token = ta_doc.get('http_token')
        if not all(isinstance(v, str) and v for v in (username, email, password, http_token)):
            return False
        if not _verify_test_account_password(project, values[PG], email, password, expected_username=username):
            return False
        if mega2_cid is None:
            return False
        if not _verify_test_account_http_token(project, values[PG], username, http_token):
            return False
    return True


def scram_sha256_verifier(password, *, salt=None, iterations=4096):
    secret = checked(password).encode('utf-8')
    raw_salt = os.urandom(16) if salt is None else salt
    salted = hashlib.pbkdf2_hmac('sha256', secret, raw_salt, iterations, dklen=32)
    client_key = hmac.new(salted, b'Client Key', hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b'Server Key', hashlib.sha256).digest()
    return (f'SCRAM-SHA-256${iterations}:{base64.b64encode(raw_salt).decode("ascii")}'
            f'${base64.b64encode(stored_key).decode("ascii")}:{base64.b64encode(server_key).decode("ascii")}')


def _reject_dsn_credential_query(uri):
    for qkey, _qval in parse_qsl(uri.query, keep_blank_values=True):
        if qkey.lower() in ('password', 'passfile', 'hostaddr', 'host', 'port', 'service', 'user'):
            raise Refusal('INVALID_PG_ADDRESS')


def _dsn_target_identity(dsn):
    uri = urlsplit(checked(dsn))
    if uri.scheme not in ('postgres', 'postgresql') or not uri.hostname:
        raise Refusal('INVALID_PG_ADDRESS')
    _reject_dsn_credential_query(uri)
    role = unquote(uri.username or '')
    if not re.fullmatch(ROLE_RE, role):
        raise Refusal('INVALID_ROTATION_ROLE')
    external = f'{uri.hostname}:{_dsn_port(uri)}'
    return role, external, unquote(uri.password or '')


def _dsn_without_password(dsn, *, user=None):
    uri = urlsplit(checked(dsn))
    if uri.scheme not in ('postgres', 'postgresql') or not uri.hostname:
        raise Refusal('INVALID_PG_ADDRESS')
    _reject_dsn_credential_query(uri)
    target_user = unquote(uri.username or '') if user is None else checked(user)
    if not target_user:
        raise Refusal('INVALID_ROTATION_ROLE')
    host = f'[{uri.hostname}]' if ':' in uri.hostname else uri.hostname
    netloc = f'{quote(target_user, safe="")}@{host}:{_dsn_port(uri)}'
    return uri._replace(netloc=netloc).geturl()


def external_pg(dsn, password, sql):
    clean_dsn = _dsn_without_password(dsn)
    env = dict(os.environ)
    for var in ('PGSERVICE', 'PGSERVICEFILE', 'PGOPTIONS', 'PGSSLMODE', 'PGHOSTADDR', 'PGPORT'):
        env.pop(var, None)
    env['PGPASSWORD'] = checked(password)
    env['PGPASSFILE'] = os.devnull
    env['LC_ALL'] = 'C'
    command = ['psql', '-X', '-w', '-qAt', '-v', 'ON_ERROR_STOP=1', clean_dsn]
    return quiet(command, sql + '\n', env=env)


def _find_external_env_target(root, *, expected_external=None, expected_role=None):
    for service in ('mega2', 'megaui-next', 'megaui-collab', 'website-db-init', 'mega2-migrator'):
        path = Path(root) / (service + '.env')
        if not path.exists():
            continue
        for key, value in read_env(path).items():
            if key not in DB_KEYS:
                continue
            uri = urlsplit(checked(value))
            if uri.scheme not in ('postgres', 'postgresql') or not uri.hostname:
                continue
            if expected_external is None and _is_local_pg_host(uri.hostname):
                continue
            external = f'{uri.hostname}:{_dsn_port(uri)}'
            if expected_external and not _endpoint_matches(external, expected_external):
                continue
            raw_role = unquote(uri.username or '')
            if expected_role and raw_role != expected_role:
                continue
            role, external, pw = _dsn_target_identity(value)
            return role, external, value, checked(pw)
    return None


def _has_saved_business_dsn(root):
    for service in ('mega2', 'megaui-next', 'megaui-collab', 'website-db-init', 'mega2-migrator'):
        path = Path(root) / (service + '.env')
        if not path.exists():
            continue
        for key in read_env(path):
            if key in DB_KEYS:
                return True
    return False


class PgRotation:
    def __init__(self, run, old, *, alter_run=None, admin_check=None):
        self.run = run
        self.old = old
        self.alter_run = run if alter_run is None else alter_run
        self.admin_check = admin_check

    def login(self, role, password):
        try:
            user = self.run(password, 'BEGIN READ ONLY; SELECT current_user; ROLLBACK;').strip()
        except Refusal as exc:
            if exc.code == 'AUTH_REJECTED':
                return False
            raise
        if user != role:
            raise Refusal('ROTATION_LOGIN_FAILED')
        wrong = 'invalid-' + secrets.token_hex(8)
        while wrong == password:
            wrong = 'invalid-' + secrets.token_hex(8)
        try:
            self.run(wrong, 'BEGIN READ ONLY; SELECT current_user; ROLLBACK;')
        except Refusal as exc:
            if exc.code == 'AUTH_REJECTED':
                return True
            raise
        raise Refusal('ROTATION_LOGIN_FAILED')

    def check_admin(self):
        if self.admin_check is not None:
            self.admin_check()

    def alter(self, sql, password):
        if not re.fullmatch('[a-f0-9]{64}', password):
            raise Refusal('INVALID_ROTATION_SECRET')
        verifier = scram_sha256_verifier(password)
        stmt = sql.replace('ALTER USER ', 'ALTER ROLE ', 1)
        self.alter_run(self.old, stmt.replace('%s', "'" + verifier + "'") + ';')


def _external_backend(root, role, external, login_dsn, old_pw, ext_admin):
    if ext_admin:
        _dsn_without_password(ext_admin)
        admin_uri = urlsplit(checked(ext_admin))
        if f'{admin_uri.hostname}:{_dsn_port(admin_uri)}' != external:
            raise Refusal('ROTATION_TARGET_CHANGED')
        admin_role = unquote(admin_uri.username or '')
        admin_pw = checked(unquote(admin_uri.password or ''))
        alter_run = lambda _pw, sql: external_pg(ext_admin, admin_pw, sql)
        def admin_check():
            admin_rot = PgRotation(lambda pw, sql: external_pg(ext_admin, pw, sql), admin_pw)
            if admin_rot.login(admin_role, admin_pw) is not True:
                raise Refusal('AUTH_REJECTED')
    else:
        alter_run = None
        admin_check = None
    login_run = lambda pw, sql: external_pg(login_dsn, pw, sql)
    return PgRotation(login_run, old_pw, alter_run=alter_run, admin_check=admin_check)


def _model_sources(root, values, model=None, *, include_previous=True):
    previous = root / 'deploy-local.compose.yml'
    sources = []
    if include_previous and os.path.lexists(previous):
        _assert_safe_path(previous)
        sources.append(previous)
    if model is None and values.get('compose.file'):
        sources.append(values['compose.file'])
    return sources


def _resolved_models(root, values, model=None, *, saved_model=None):
    project = values.get('deployment.project_name') or root.name
    models = []
    if model is not None:
        models.append(model)
    if saved_model is not None:
        models.append(saved_model)
    for source in _model_sources(root, values, model=model, include_previous=(saved_model is None)):
        try:
            cfg = json.loads(quiet(['docker', 'compose', '-p', project, '-f', str(source), 'config', '--format', 'json']))
        except (Refusal, json.JSONDecodeError):
            return None
        models.append(cfg)
    return models


def _normalize_pgdata_env(pg_svc):
    env = pg_svc.get('environment')
    pgdata_env = None
    if isinstance(env, dict):
        pgdata_env = env.get('PGDATA')
    elif isinstance(env, list):
        for item in env:
            if isinstance(item, str) and item.startswith('PGDATA='):
                pgdata_env = item.split('=', 1)[1]
    if pgdata_env and str(pgdata_env).startswith('/'):
        return posixpath.normpath(str(pgdata_env)), True
    image = str(pg_svc.get('image') or '').strip()
    if image:
        name_part = image.split('@', 1)[0].rsplit('/', 1)[-1]
        if ':' in name_part:
            tag = name_part.split(':', 1)[1]
            match = re.match(r'^(\d+)(?:[.\-_]|$)', tag)
            if match and int(match.group(1)) >= 18:
                return f'/var/lib/postgresql/{match.group(1)}/docker', False
    return '/var/lib/postgresql/data', False


def _is_pgdata_mount_target(target, pgdata_env=None):
    if not target:
        return False
    norm = posixpath.normpath(str(target))
    if not norm.startswith('/'):
        return False
    env_norm = posixpath.normpath(str(pgdata_env)) if (pgdata_env and str(pgdata_env).startswith('/')) else '/var/lib/postgresql/data'
    return norm == '/' or norm == env_norm or env_norm.startswith(norm + '/')


def _best_pgdata_mounts(volumes, pgdata_env):
    best_len = -1
    best_mounts = []
    for mount in volumes or []:
        mtype = None
        src = None
        target = None
        if isinstance(mount, dict):
            mtype = mount.get('type')
            src = mount.get('source')
            target = mount.get('target')
        elif isinstance(mount, str) and ':' in mount:
            parts = mount.split(':')
            src = parts[0]
            target = parts[1] if len(parts) > 1 else ''
            mtype = 'bind' if ('/' in src or src.startswith('.')) else 'volume'
        if not target or not _is_pgdata_mount_target(target, pgdata_env):
            continue
        norm_target = posixpath.normpath(str(target))
        tlen = len(norm_target)
        if tlen > best_len:
            best_len = tlen
            best_mounts = [(mtype, src, norm_target)]
        elif tlen == best_len:
            best_mounts.append((mtype, src, norm_target))
    return best_len, best_mounts


def _safe_subdir_retained(base, rel_parts):
    cur = Path(base)
    for part in rel_parts:
        if not part or part == '.':
            continue
        cur = cur / part
        try:
            info = cur.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode):
            raise Refusal('UNSAFE_BIND')
    return retained(cur)


def _pgdata_path_known(pg_svc):
    env = pg_svc.get('environment')
    pgdata_env = None
    if isinstance(env, dict):
        pgdata_env = env.get('PGDATA')
    elif isinstance(env, list):
        for item in env:
            if isinstance(item, str) and item.startswith('PGDATA='):
                pgdata_env = item.split('=', 1)[1]
    if pgdata_env and str(pgdata_env).startswith('/'):
        return True
    image = str(pg_svc.get('image') or '').strip()
    if image:
        name_part = image.split('@', 1)[0].rsplit('/', 1)[-1]
        if ':' in name_part:
            tag = name_part.split(':', 1)[1]
            if re.match(r'^(\d+)(?:[.\-_]|$)', tag):
                return True
    return False


def _retained_pgdata_subdir(src, norm_target, pgdata_env, pgdata_explicit=True, *, pgdata_known=None):
    if not src or not retained(src):
        return False
    known = pgdata_explicit if pgdata_known is None else bool(pgdata_known)
    if not known and norm_target == '/var/lib/postgresql':
        src_path = Path(src)
        try:
            info = src_path.lstat()
        except OSError:
            return True
        if not stat.S_ISDIR(info.st_mode):
            return True
        if (src_path / 'PG_VERSION').exists() or (src_path / 'PG_VERSION').is_symlink():
            return True
        if _safe_subdir_retained(src_path, ('data',)):
            return True
        try:
            entries = list(src_path.iterdir())
        except OSError:
            return True
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir() and _safe_subdir_retained(entry, ('docker',)):
                return True
        return False
    rel = posixpath.relpath(pgdata_env, norm_target)
    if rel == '.':
        return True
    return _safe_subdir_retained(src, rel.split('/'))


def _resolve_live_pg_pgdata(project):
    if not project:
        return None
    ids = [
        line.strip()
        for line in _try_quiet([
            'docker', 'ps', '-q',
            '--filter', 'label=com.docker.compose.project=' + project,
            '--filter', 'label=com.docker.compose.service=postgres',
        ]).splitlines()
        if line.strip()
    ]
    if len(ids) != 1:
        return None
    cid = ids[0]
    try:
        env_list = json.loads(_try_quiet(['docker', 'inspect', '--format', '{{json .Config.Env}}', cid]) or 'null')
    except json.JSONDecodeError:
        return None
    if not isinstance(env_list, list):
        return None
    has_pgdata_env = any(isinstance(item, str) and item.startswith('PGDATA=') for item in env_list)
    image_str = ''
    if not has_pgdata_env:
        image_str = _try_quiet(['docker', 'inspect', '--format', '{{.Config.Image}}', cid]).strip()
    actual_svc = {'environment': env_list, 'image': image_str}
    if not _pgdata_path_known(actual_svc):
        return None
    actual_pgdata, _ = _normalize_pgdata_env(actual_svc)
    return actual_pgdata


def _has_other_pg_mount(volumes, best_mounts):
    if not best_mounts:
        return False
    targets = set()
    for mount in volumes or []:
        target = None
        if isinstance(mount, dict):
            target = mount.get('target')
        elif isinstance(mount, str) and ':' in mount:
            parts = mount.split(':')
            target = parts[1] if len(parts) > 1 else ''
        if target:
            norm = posixpath.normpath(str(target))
            if norm.startswith('/'):
                targets.add(norm)
    matched_targets = {matched_target for _mtype, _src, matched_target in best_mounts}
    for _mtype, _src, matched_target in best_mounts:
        prefix = '/' if matched_target == '/' else matched_target + '/'
        if any(t != matched_target and t.startswith(prefix) for t in targets):
            return True
    return any(
        t not in matched_targets and (t == '/var/lib/postgresql' or t.startswith('/var/lib/postgresql/'))
        for t in targets
    )


def _resolve_pgdata_mounts(pg_svc, *, project=None, pgdata_hint=None):
    pgdata_env, pgdata_explicit = _normalize_pgdata_env(pg_svc)
    pgdata_known = _pgdata_path_known(pg_svc)
    volumes = pg_svc.get('volumes') or []
    _best_len, best_mounts = _best_pgdata_mounts(volumes, pgdata_env)
    unresolved_parent_bind = (
        not pgdata_known
        and len(best_mounts) == 1
        and best_mounts[0][0] == 'bind'
        and best_mounts[0][2] != pgdata_env
        and retained(best_mounts[0][1])
        and not _retained_pgdata_subdir(
            best_mounts[0][1], best_mounts[0][2], pgdata_env, pgdata_explicit, pgdata_known=False
        )
    )
    if not pgdata_known and (not best_mounts or unresolved_parent_bind or _has_other_pg_mount(volumes, best_mounts)):
        resolved_pg = _resolve_live_pg_pgdata(project) or pgdata_hint
        if resolved_pg:
            pgdata_env = posixpath.normpath(str(resolved_pg))
            pgdata_known = True
            _best_len, best_mounts = _best_pgdata_mounts(volumes, pgdata_env)
    return pgdata_env, pgdata_explicit, pgdata_known, best_mounts


def _classify_pgdata_mount(model, values=None, *, project=None, pgdata_hint=None):
    vals = values or {}
    if vals.get('database.mode') == 'external' or vals.get('database.external_mega2_url'):
        return 'non_bind'
    pg_svc = (model.get('services') or {}).get('postgres')
    if not isinstance(pg_svc, dict):
        return 'no_pg'
    pgdata_env, pgdata_explicit, pgdata_known, best_mounts = _resolve_pgdata_mounts(
        pg_svc, project=project, pgdata_hint=pgdata_hint
    )
    if not best_mounts:
        return 'unknown'
    if len(best_mounts) > 1:
        return 'ambiguous'
    mtype, src, norm_target = best_mounts[0]
    if mtype == 'bind':
        if _retained_pgdata_subdir(src, norm_target, pgdata_env, pgdata_explicit, pgdata_known=pgdata_known):
            return 'retained_bind'
        return 'empty_bind'
    return 'non_bind'


def _pg_bind_mounts_retained(model, values=None):
    return _classify_pgdata_mount(model, values) == 'retained_bind'


def _intended_pg_storage(root, values, *, model=None, saved_model=None, project=None, pgdata_hint=None):
    if values.get('database.mode') == 'external' or values.get('database.external_mega2_url'):
        return None
    eff_project = project or values.get('deployment.project_name') or Path(root).name
    models = []
    if saved_model is not None:
        models.append(saved_model)
    if model is not None:
        models.append(model)
    if not models:
        resolved = _resolved_models(Path(root), values, model=model, saved_model=saved_model)
        if resolved:
            models.extend(resolved)
    for cfg in models:
        pg_svc = (cfg.get('services') or {}).get('postgres')
        if not isinstance(pg_svc, dict):
            continue
        pgdata_env, pgdata_explicit, pgdata_known, best_mounts = _resolve_pgdata_mounts(
            pg_svc, project=eff_project, pgdata_hint=pgdata_hint
        )
        if len(best_mounts) == 1:
            mtype, src, norm_target = best_mounts[0]
            if mtype == 'bind' and src:
                return {
                    'source': os.path.realpath(os.path.abspath(src)),
                    'target': norm_target,
                    'pgdata': pgdata_env if pgdata_known else None,
                    'pgdata_explicit': bool(pgdata_explicit),
                }
    return None


def _pg_storage_matches(a, b, *, allow_unknown_pgdata=False):
    if a is None and b is None:
        return True
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    a_src = a.get('source')
    b_src = b.get('source')
    if not isinstance(a_src, str) or not a_src or not isinstance(b_src, str) or not b_src:
        return False
    a_src_real = os.path.realpath(os.path.abspath(a_src))
    b_src_real = os.path.realpath(os.path.abspath(b_src))
    if a_src_real != b_src_real:
        return False
    a_tgt = posixpath.normpath(a['target']) if isinstance(a.get('target'), str) and a['target'] else None
    b_tgt = posixpath.normpath(b['target']) if isinstance(b.get('target'), str) and b['target'] else None
    if a_tgt != b_tgt:
        return False
    a_pg = posixpath.normpath(a['pgdata']) if isinstance(a.get('pgdata'), str) and a['pgdata'] else None
    b_pg = posixpath.normpath(b['pgdata']) if isinstance(b.get('pgdata'), str) and b['pgdata'] else None
    if a_pg is not None and b_pg is not None:
        return a_pg == b_pg
    if a_pg is None and b_pg is None:
        return True
    if not allow_unknown_pgdata or a_tgt is None:
        return False
    known_pg = a_pg or b_pg
    return _retained_pgdata_subdir(a_src_real, a_tgt, known_pg, True, pgdata_known=True)


def retained_pg_bind(root, values, *, model=None, saved_model=None, allow_path_fallback=True):
    """Retained host bind mount specifically backing PostgreSQL PGDATA."""
    root = Path(root)
    if values.get('database.mode') == 'external' or values.get('database.external_mega2_url'):
        return False
    project = values.get('deployment.project_name') or root.name
    models = _resolved_models(root, values, model=model, saved_model=saved_model)
    if models is None:
        return False
    if models:
        if saved_model is not None:
            saved_status = _classify_pgdata_mount(saved_model, values, project=project)
            if saved_status == 'retained_bind':
                return True
            if saved_status in ('empty_bind', 'non_bind', 'ambiguous', 'unknown', 'no_pg'):
                return False
        statuses = [_classify_pgdata_mount(cfg, values, project=project) for cfg in models]
        if 'ambiguous' in statuses:
            return False
        if 'retained_bind' in statuses:
            return True
        if any(status in ('empty_bind', 'non_bind', 'unknown') for status in statuses):
            return False
        has_pg_service = any('postgres' in (cfg.get('services') or {}) for cfg in models)
        return allow_path_fallback and has_pg_service and retained(values.get('paths.postgres_dir'))
    return allow_path_fallback and retained(values.get('paths.postgres_dir'))


def retained_bind_storage(root, values, existing=False, *, model=None, saved_model=None):
    """Host bind mounts (or explicitly retained host paths) still holding data."""
    root = Path(root)
    if existing or any(retained(values.get(k)) for k in ('paths.postgres_dir', 'paths.rustfs_dir', 'paths.redis_dir', 'paths.mega2_data_dir')):
        return True
    models = _resolved_models(root, values, model=model, saved_model=saved_model)
    if models is None:
        return False
    return any(retained_mounts(cfg, values) for cfg in models)


def retained_project(root, values, existing, *, model=None, saved_model=None, prior_values=None, prior_model=None):
    root = Path(root)
    project = values.get('deployment.project_name') or root.name
    if existing or any(retained(values.get(k)) for k in ('paths.postgres_dir', 'paths.rustfs_dir', 'paths.redis_dir', 'paths.mega2_data_dir')):
        return True
    if prior_values and any(retained(prior_values.get(k)) for k in ('paths.postgres_dir', 'paths.rustfs_dir', 'paths.redis_dir', 'paths.mega2_data_dir')):
        return True
    if prior_model is not None and inspect_model_storage(project, prior_model, prior_values or values):
        return True
    if prior_model is None and prior_values and prior_values.get('compose.file'):
        try:
            prior_cfg = json.loads(quiet(['docker', 'compose', '-p', project, '-f', str(prior_values['compose.file']), 'config', '--format', 'json']))
        except (Refusal, json.JSONDecodeError):
            return True
        configure_binds(prior_cfg, prior_values)
        if inspect_model_storage(project, prior_cfg, prior_values):
            return True
    models = _resolved_models(root, values, model=model, saved_model=saved_model)
    if models is None:
        return True
    for cfg in models:
        if inspect_model_storage(project, cfg, values):
            return True
    if quiet(['docker', 'ps', '-aq', '--filter', 'label=com.docker.compose.project=' + project]).strip():
        return True
    if not models and inspect_volumes(project):
        return True
    return False


def _model_pg_address(cfg):
    if not isinstance(cfg, dict):
        return None
    services = cfg.get('services') or {}
    if not isinstance(services, dict):
        return None
    for svc_name, keys in (
        ('mega2', ('MEGA_DATABASE__DB_URL',)),
        ('megaui-next', ('DATABASE_URL',)),
        ('website-db-init', ('DATABASE_URL', 'DATABASE_ADMIN_URL')),
    ):
        env = (services.get(svc_name) or {}).get('environment')
        raw_url = None
        if isinstance(env, dict):
            for key in keys:
                if env.get(key):
                    raw_url = env.get(key)
                    break
        elif isinstance(env, list):
            for item in env:
                if isinstance(item, str) and '=' in item:
                    k, v = item.split('=', 1)
                    if k in keys and v:
                        raw_url = v
                        break
        if isinstance(raw_url, str) and raw_url:
            uri = urlsplit(raw_url)
            if uri.hostname:
                return f'{uri.hostname}:{_dsn_port(uri)}'
    pg_svc = services.get('postgres')
    mega2_svc = services.get('mega2')
    if not isinstance(pg_svc, dict):
        return None
    mega2_net = mega2_svc.get('network_mode') if isinstance(mega2_svc, dict) else None
    pg_net = pg_svc.get('network_mode')
    if mega2_net == 'host' or pg_net == 'host':
        for entry in pg_svc.get('ports') or []:
            if isinstance(entry, dict):
                proto = entry.get('protocol') or 'tcp'
                if not isinstance(proto, str) or proto.strip().lower() != 'tcp':
                    continue
                target = entry.get('target')
                published = entry.get('published')
                if str(target) == '5432' and published:
                    host_ip = entry.get('host_ip') or '127.0.0.1'
                    return f'{host_ip}:{published}'
            elif isinstance(entry, str):
                spec, sep, proto = entry.rpartition('/')
                if not sep:
                    spec = entry
                    proto = 'tcp'
                if proto.strip().lower() != 'tcp':
                    continue
                parts = spec.rsplit(':', 2)
                if len(parts) == 3 and parts[2] == '5432' and parts[1]:
                    return f'{parts[0] or "127.0.0.1"}:{parts[1]}'
                if len(parts) == 2 and parts[1] == '5432' and parts[0]:
                    return f'127.0.0.1:{parts[0]}'
        return '127.0.0.1:5432' if pg_net == 'host' else '127.0.0.1:15433'
    if isinstance(mega2_svc, dict) or 'postgres' in services:
        return 'postgres:5432'
    return None


def _model_host_pg_published_addresses(cfg):
    if not isinstance(cfg, dict):
        return None
    services = cfg.get('services') or {}
    if not isinstance(services, dict):
        return None
    pg_svc = services.get('postgres')
    mega2_svc = services.get('mega2')
    if not isinstance(pg_svc, dict) or not isinstance(mega2_svc, dict):
        return None
    if mega2_svc.get('network_mode') != 'host' or pg_svc.get('network_mode') == 'host':
        return None
    addrs = []
    for entry in pg_svc.get('ports') or []:
        if isinstance(entry, dict):
            proto = entry.get('protocol') or 'tcp'
            if not isinstance(proto, str) or proto.strip().lower() != 'tcp':
                continue
            target = entry.get('target')
            published = entry.get('published')
            if str(target) == '5432' and published:
                host_ip = entry.get('host_ip') or '127.0.0.1'
                addrs.append(f'{host_ip}:{published}')
        elif isinstance(entry, str):
            spec, sep, proto = entry.rpartition('/')
            if not sep:
                spec = entry
                proto = 'tcp'
            if proto.strip().lower() != 'tcp':
                continue
            parts = spec.rsplit(':', 2)
            if len(parts) == 3 and parts[2] == '5432' and parts[1]:
                addrs.append(f'{parts[0] or "127.0.0.1"}:{parts[1]}')
            elif len(parts) == 2 and parts[1] == '5432' and parts[0]:
                addrs.append(f'127.0.0.1:{parts[0]}')
    return addrs or ['__UNPUBLISHED__']


def _model_host_pg_published_address(cfg):
    addrs = _model_host_pg_published_addresses(cfg)
    return None if addrs is None else addrs[0]


def _host_endpoints_compatible(consumer_ep, published_ep):
    if isinstance(published_ep, (list, tuple, set)):
        return any(_host_endpoints_compatible(consumer_ep, ep) for ep in published_ep)
    if not published_ep or published_ep == '__UNPUBLISHED__':
        return False
    chost, _, cport = str(consumer_ep).rpartition(':')
    phost, _, pport = str(published_ep).rpartition(':')
    chost = chost.strip('[]').lower()
    phost = phost.strip('[]').lower()
    if not cport or cport != pport:
        return False
    if chost == phost:
        return True
    if chost == 'postgres' or phost == 'postgres':
        return False
    if chost in ('127.0.0.1', 'localhost'):
        return phost in ('127.0.0.1', '0.0.0.0', 'localhost')
    if chost == '::1':
        return phost in ('::1', '::')
    try:
        addr = ipaddress.ip_address(chost)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv4Address):
        return phost == '0.0.0.0'
    if isinstance(addr, ipaddress.IPv6Address):
        return phost == '::'
    return False


def _observe_pending_wal_tx(root):
    root = Path(root)
    if not (root.exists() and _has_pending_wal(root)):
        return None
    try:
        doc = json.loads(read_private(root / WAL))
    except (Refusal, OSError, ValueError, json.JSONDecodeError):
        return '__OBSERVED_UNREADABLE__'
    if isinstance(doc, dict) and isinstance(doc.get('tx_id'), str) and doc['tx_id']:
        return doc['tx_id']
    return '__OBSERVED_UNREADABLE__'


def regenerate_project(root, values, existing=False, *, model=None, saved_model=None,
                       address='postgres:5432', dry_run=False, expected_address=None,
                       allow_pg_path_fallback=True, prior_values=None, prior_model=None,
                       explicit_compose=False, explicit_pg_override=False,
                       explicit_options=None, explicit_pg_port=None):
    root = Path(root)
    project = values.get('deployment.project_name') or root.name
    expected_addr = expected_address if expected_address is not None else (
        address if (model is not None or saved_model is not None) else None
    )
    sslmode = values.get('database.sslmode')
    if sslmode is not None and sslmode not in SSLMODES:
        raise Refusal('INVALID_SSLMODE')
    mode = values.get('deployment.mode')
    supplied_biz = [(k, values[k]) for k in EXTERNAL_BIZ_KEYS if values.get(k)]
    ext_admin = values.get('database.external_admin_url')
    if ext_admin and sslmode is not None:
        ext_admin = with_sslmode(ext_admin, sslmode)
    biz_identities = [_dsn_target_identity(dsn) for _, dsn in supplied_biz]
    if len({role for role, _ext, _ in biz_identities}) > 1:
        raise Refusal('ROTATION_TARGET_CHANGED')
    if biz_identities:
        base_ext = biz_identities[0][1]
        if any(not _endpoint_matches(ext, base_ext) for _r, ext, _pw in biz_identities[1:]):
            raise Refusal('ROTATION_TARGET_CHANGED')
    if len({pw for _, _, pw in biz_identities if pw}) > 1:
        raise Refusal('CREDENTIAL_CONFLICT')
    if _has_pending_wal(root):
        record = json.loads(read_private(root / WAL))
        if not isinstance(record, dict):
            raise Refusal('INVALID_ROTATION_RECORD')
        external = record.get('external')
        role = record.get('role')
        if external:
            _assert_unambiguous_external_target(root, external)
            for s_role, s_ext, _ in biz_identities:
                if s_role != role or not _endpoint_matches(s_ext, external):
                    raise Refusal('ROTATION_TARGET_CHANGED')
            if not isinstance(role, str) or not re.fullmatch(ROLE_RE, role):
                raise Refusal('INVALID_ROTATION_ROLE')
            found = _find_external_env_target(root, expected_external=external, expected_role=role)
            if not found:
                raise Refusal('ROTATION_TARGET_MISSING')
            _, _, env_dsn, old_pw = found
            login_dsn = supplied_biz[0][1] if supplied_biz else env_dsn
            if sslmode is not None:
                login_dsn = with_sslmode(login_dsn, sslmode)
            backend = _external_backend(root, role, external, login_dsn, old_pw, ext_admin)
            caller_passwords = [pw for _, _, pw in biz_identities if pw]
            return rotate(root, role, backend, external=external, regenerate=True,
                          dry_run=dry_run, mode=mode, caller_passwords=caller_passwords)
        if biz_identities or ext_admin or values.get('database.mode') == 'external':
            raise Refusal('ROTATION_TARGET_CHANGED')
        effective_expected = expected_addr
        if 'local_endpoint' in record:
            wal_ep = record['local_endpoint']
            if not isinstance(wal_ep, str) or not wal_ep:
                raise Refusal('INVALID_ROTATION_RECORD')
            if expected_addr and wal_ep != expected_addr:
                raise Refusal('CREDENTIAL_CONFLICT')
            effective_expected = wal_ep
        if not os.path.lexists(root / 'postgres.env'):
            raise Refusal('ROTATION_TARGET_MISSING')
        norm_wal_bind = None
        if 'pg_bind' in record:
            norm_wal_bind = _validate_and_normalize_pg_bind(record['pg_bind'], require_complete=False)
        wal_pgdata = norm_wal_bind['pgdata'] if norm_wal_bind is not None else None
        model_storage = _intended_pg_storage(root, values, model=model, project=project, pgdata_hint=wal_pgdata) if model is not None else None
        if (explicit_compose or explicit_pg_override) and model is not None:
            model_status = _classify_pgdata_mount(model, values, project=project, pgdata_hint=wal_pgdata)
            if model_status in ('unknown', 'ambiguous'):
                raise Refusal('ROTATION_TARGET_CHANGED')
            if norm_wal_bind is not None and not _pg_storage_matches(model_storage, norm_wal_bind, allow_unknown_pgdata=True):
                raise Refusal('ROTATION_TARGET_CHANGED')
            if model_status == 'non_bind' and norm_wal_bind is not None:
                raise Refusal('ROTATION_TARGET_CHANGED')
        saved_storage = None
        if saved_model is not None:
            saved_status = _classify_pgdata_mount(saved_model, values, project=project, pgdata_hint=wal_pgdata)
            saved_storage = _intended_pg_storage(root, values, saved_model=saved_model, project=project, pgdata_hint=wal_pgdata)
            if saved_status != 'retained_bind' or saved_storage is None:
                raise Refusal('ROTATION_TARGET_CHANGED')
            if norm_wal_bind is not None and not _pg_storage_matches(saved_storage, norm_wal_bind, allow_unknown_pgdata=True):
                raise Refusal('ROTATION_TARGET_CHANGED')
        intended_storage = (
            model_storage
            if ((explicit_compose or explicit_pg_override) and model_storage is not None)
            else (saved_storage if saved_storage is not None else model_storage)
        )
        if intended_storage is None and norm_wal_bind is not None:
            norm_wal_bind = _validate_and_normalize_pg_bind(record['pg_bind'], require_complete=True)
        expected_storage = intended_storage if intended_storage is not None else norm_wal_bind
        if (
            isinstance(expected_storage, dict)
            and expected_storage.get('pgdata') is None
            and norm_wal_bind is not None
            and norm_wal_bind.get('pgdata')
        ):
            expected_storage = dict(expected_storage, pgdata=norm_wal_bind['pgdata'])
        if expected_storage is None:
            raise Refusal('ROTATION_TARGET_CHANGED')
        old = read_env(root / 'postgres.env')['POSTGRES_PASSWORD']
        backend = PgRotation(lambda pw, sql: local_pg(project, pw, sql), old)
        prev_storage = getattr(_PG_STORAGE_TLS, 'expected', None)
        _PG_STORAGE_TLS.expected = expected_storage
        try:
            return rotate(root, 'mega2', backend, regenerate=True, dry_run=dry_run,
                          expected_address=effective_expected, mode=mode,
                          expected_storage=expected_storage)
        finally:
            _PG_STORAGE_TLS.expected = prev_storage
    if biz_identities or ext_admin:
        if not biz_identities:
            raise Refusal('ROTATION_TARGET_MISSING')
        role, external, biz_pw = biz_identities[0]
        _assert_unambiguous_external_target(root, external)
        targets = rotation_targets(root, role, external)
        if len(set(targets.values())) != 1:
            raise Refusal('CREDENTIAL_CONFLICT')
        _assert_no_inline_rotation_consumers(root, role, external, targets)
        old_pw = next(iter(targets.values()))
        if any(pw != old_pw for _r, _e, pw in biz_identities if pw):
            raise Refusal('CREDENTIAL_CONFLICT')
        login_dsn = supplied_biz[0][1]
        if sslmode is not None:
            login_dsn = with_sslmode(login_dsn, sslmode)
        backend = _external_backend(root, role, external, login_dsn, old_pw, ext_admin)
        _validate_rotated_payload_sizes(root, targets, '0' * 64)
        return rotate(root, role, backend, external=external, regenerate=True, dry_run=dry_run, mode=mode)
    if values.get('database.mode') == 'external':
        if (root / 'postgres.env').exists():
            raise Refusal('EXTERNAL_PG_STATE_CONFLICT')
        raise Refusal('ROTATION_TARGET_MISSING')
    if not (root / 'postgres.env').exists():
        if _has_saved_business_dsn(root):
            raise Refusal('ROTATION_TARGET_MISSING')
    if prior_values:
        for pkey in ('paths.postgres_dir', 'paths.rustfs_dir', 'paths.redis_dir', 'paths.mega2_data_dir'):
            pval = prior_values.get(pkey)
            if pval and retained(pval):
                cval = values.get(pkey)
                if not cval or os.path.realpath(Path(pval).expanduser()) != os.path.realpath(Path(cval).expanduser()):
                    raise Refusal('ROTATION_REQUIRED')
    if retained_pg_bind(root, values, model=model, saved_model=saved_model, allow_path_fallback=allow_pg_path_fallback):
        if not (root / 'postgres.env').exists():
            raise Refusal('ROTATION_TARGET_MISSING')
        expected_storage = _intended_pg_storage(root, values, model=model, saved_model=saved_model)
        if expected_storage is None and any(
            isinstance(cfg, dict) and isinstance((cfg.get('services') or {}).get('postgres'), dict)
            for cfg in (model, saved_model)
        ):
            raise Refusal('ROTATION_REQUIRED')
        old = read_env(root / 'postgres.env')['POSTGRES_PASSWORD']
        backend = PgRotation(lambda pw, sql: local_pg(project, pw, sql), old)
        prev_storage = getattr(_PG_STORAGE_TLS, 'expected', None)
        _PG_STORAGE_TLS.expected = expected_storage
        try:
            return rotate(root, 'mega2', backend, regenerate=True, dry_run=dry_run,
                          expected_address=expected_addr, mode=mode,
                          expected_storage=expected_storage)
        finally:
            _PG_STORAGE_TLS.expected = prev_storage
    if retained_project(root, values, existing, model=model, saved_model=saved_model,
                        prior_values=prior_values, prior_model=prior_model):
        raise Refusal('ROTATION_REQUIRED')
    explicit = {k: v for k, v in values.items() if k in WEB_SECRETS.values() and v is not None} if mode == 'megaui' else None
    return adopt(root, None, mode, empty=True, regenerate=True, dry_run=dry_run, explicit_secrets=explicit,
                 address=address, model=model, values=values, explicit_options=explicit_options,
                 explicit_pg_port=explicit_pg_port, prior_model=prior_model)


def _apply_local_with_meta(root, values, existing, address, dry_run=False, wipe=False, *, model=None):
    root = Path(root)
    mode = values['deployment.mode']
    keys = set(required(mode))
    if mode == 'megaui':
        keys.update(WEB_SECRETS.values())
    explicit = {k: v for k, v in values.items() if k in keys and v is not None}
    ignore_raw = values.get('_ignore_legacy_files') or ''
    ignore_files = {item.strip() for item in ignore_raw.split(',') if item.strip()}
    gen_pre = _read_generation(root) if (not wipe and root.exists()) else None
    saved_pre = saved_values(root) if (not wipe and root.exists()) else {}
    if dry_run and not wipe and (gen_pre is None or gen_pre.get('complete') is True) and saved_pre and generation_complete(root, mode, address=address):
        env = adopt(root, None, mode, explicit_secrets=explicit, dry_run=True,
                    address=address, ignore_files=ignore_files, model=model)
        return env, None, False
    vol_exc = None
    try:
        existing = bool(existing) or inspect_volumes(root.name, model=model)
    except Refusal as exc:
        existing = bool(existing)
        vol_exc = exc
    has_retained_bind = (
        retained(values.get('paths.postgres_dir'))
        or retained(values.get('paths.rustfs_dir'))
        or (bool(model) and retained_mounts(model, values))
    )
    gen_doc = _read_generation(root) if (not wipe and root.exists()) else None
    has_cred_evidence = (not wipe) and _has_project_credential_evidence(root, ignore_files=ignore_files)
    disposable_incomplete = (
        not wipe
        and vol_exc is None
        and _is_disposable_incomplete_generation(
            root, existing=existing, has_retained_bind=has_retained_bind, gen_doc=gen_doc
        )
    )
    saved = {} if (wipe or disposable_incomplete or not root.exists()) else saved_values(root)
    has_incomplete_saved = (not disposable_incomplete) and bool(saved) and not generation_complete(root, mode, address=address, ignore_files=ignore_files)
    has_legacy = (
        False
        if has_incomplete_saved
        else _should_adopt_legacy(
            root, existing=existing, ignore_files=ignore_files, raise_on_probe_error=has_cred_evidence
        )
    )
    if not wipe and (has_legacy or has_incomplete_saved):
        base_compose = values.get('_base_compose') or values.get('compose.file')
        def probe(data, *, read_only):
            return live_probe(root.name, data, read_only=read_only, root=root, address=address)
        try:
            env = adopt(root, probe, mode, explicit_secrets=explicit, dry_run=dry_run,
                        address=address, base_compose=base_compose, ignore_files=ignore_files, model=model)
            is_complete_non_adopted = bool(saved and generation_complete(root, mode, address=address, ignore_files=ignore_files))
            adopted_flag = None if is_complete_non_adopted else True
            return env, adopted_flag, False
        except Refusal as exc:
            # Hand back to the DL-07 volume-bound guard ONLY when there are no saved envs,
            # no generation marker, and no adoptable legacy credentials at all.
            if (exc.code != 'LEGACY_CREDENTIAL_MISSING' or saved or any(root.glob('*.env'))
                    or _read_generation(root) is not None
                    or legacy_values(root, mode=mode, base_compose=base_compose, ignore_files=ignore_files, address=address)):
                raise
    if not wipe and vol_exc is not None and has_cred_evidence:
        raise vol_exc
    env = ensure_project_secrets(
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
    adopted_flag = False if (wipe or disposable_incomplete) else None
    return env, adopted_flag, bool(wipe or disposable_incomplete)


def apply_local(root, values, existing, address, dry_run=False, wipe=False, *, model=None):
    env, _adopted, _retire = _apply_local_with_meta(
        root, values, existing, address, dry_run=dry_run, wipe=wipe, model=model
    )
    return env


def _prepare_with_meta(root, values, existing, address, dry_run=False, wipe=False, *, model=None):
    root = Path(root)
    private_root(root)
    if _has_pending_wal(root):
        raise Refusal('ROTATION_PENDING')
    existing = existing or retained(values.get('paths.postgres_dir')) or retained(values.get('paths.rustfs_dir'))
    return _apply_local_with_meta(root, values, existing, address, dry_run=dry_run, wipe=wipe, model=model)


def prepare(root, values, existing, address, dry_run=False, wipe=False, *, model=None, verified=None):
    root = Path(root)
    private_root(root)
    if _has_pending_wal(root):
        raise Refusal('ROTATION_PENDING')
    if dry_run:
        _validate_publish_tx_read_only(root)
    if values.get('database.mode') == 'external':
        existing = bool(existing) or any(retained(values.get(k)) for k in EXTERNAL_ACTIVE_BIND_KEYS)
        return prepare_external(root, values, existing, dry_run, verified)
    existing = existing or retained(values.get('paths.postgres_dir')) or retained(values.get('paths.rustfs_dir'))
    return apply_local(root, values, existing, address, dry_run=dry_run, wipe=wipe, model=model)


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
    expected_canon = _canonical_path(expected_dir)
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
        if resolved_path != expected_path:
            resolved_p = Path(resolved_path)
            if (not os.path.isabs(resolved_path)
                    or resolved_path != os.path.abspath(resolved_path)
                    or _canonical_path(resolved_p.parent) != expected_canon
                    or resolved_p.name != svc_name + '.env'):
                raise Refusal('CREDENTIAL_CONFLICT')
            _assert_safe_path(expected_dir)
            _assert_safe_path(resolved_p)
        if check_project_label:
            labels = svc_spec.get('labels')
            if isinstance(labels, dict) and 'com.mega2.project' in labels:
                proj_label = _resolve_compose_string(str(labels['com.mega2.project']))
                if proj_label != expected_dir.name:
                    raise Refusal('CREDENTIAL_CONFLICT')


def render(root, model, env, values, *, verified=None):
    from . import compose_gen
    try:
        if values.get('database.mode') == 'external':
            project = (values or {}).get('deployment.project_name') or Path(root).name or 'mega2'
            plan = external_plan(values, values['deployment.mode'])
            if isinstance(verified, dict):
                for key in ('absent_dbs', 'website_managed_roles', 'website_controls', 'website_allowed_connect', 'website_inferred_owners'):
                    if key in verified:
                        plan[key] = list(verified[key])
                if 'managed_roles' in verified and 'website_managed_roles' not in verified:
                    plan['website_managed_roles'] = list(verified['managed_roles'])
                if 'control_and_migrator_roles' in verified and 'website_controls' not in verified:
                    plan['website_controls'] = list(verified['control_and_migrator_roles'])
                if 'website_db_oid' in verified:
                    plan['website_db_oid'] = verified['website_db_oid']
                if 'website_owner_logins' in verified and verified['website_owner_logins'] is not None:
                    if not isinstance(verified['website_owner_logins'], dict):
                        raise Refusal('EXTERNAL_PG_CATALOG_UNREADABLE')
                    plan['website_owner_logins'] = dict(verified['website_owner_logins'])
            return compose_gen.external_compose(model, root, plan, env, project=project)
        return compose_gen.secure_compose(model, root, env)
    except compose_gen.ConfigError as exc:
        raise Refusal(exc.code) from exc


def _is_feishu_explicitly_disabled(values, provenance=None):
    if not isinstance(values, dict):
        return False
    if provenance is not None:
        return (
            provenance.get('megaui.feishu.enabled') not in (None, 'default')
            and not values.get('megaui.feishu.enabled')
        )
    return ('megaui.feishu.enabled' in values) and (not values.get('megaui.feishu.enabled'))


def _strip_feishu_env_keys(web_env, values=None, provenance=None):
    if str(web_env.get('AUTH_PROVIDER') or '').strip().lower() in ('', 'feishu'):
        web_env.pop('AUTH_PROVIDER', None)
    auth_mode_raw = str(web_env.get('AUTH_MODE') or '').strip().lower()
    if auth_mode_raw not in ('', 'legacy'):
        if (
            provenance is not None
            and isinstance(values, dict)
            and provenance.get('megaui.auth.mode') not in (None, 'default')
            and str(values.get('megaui.auth.mode') or '').strip().lower() == 'legacy'
        ):
            web_env['AUTH_MODE'] = 'legacy'
        else:
            web_env.pop('AUTH_MODE', None)
    for key in ('FEISHU_APP_ID', 'FEISHU_APP_SECRET', 'ENTERPRISE_OTP_HMAC_KEY'):
        web_env.pop(key, None)


def _strip_stale_feishu_provider(model, values, provenance=None):
    if not isinstance(model, dict):
        return model
    services = model.get('services')
    if not isinstance(services, dict):
        return model
    web = services.get('megaui-next')
    if not isinstance(web, dict):
        return model
    env_raw = web.get('environment')
    if not isinstance(env_raw, (dict, list)):
        return model
    cleaned = copy.deepcopy(model)
    web_copy = cleaned['services']['megaui-next']
    if isinstance(env_raw, list):
        from . import compose_gen
        web_env = compose_gen._env_as_dict(env_raw)
        web_copy['environment'] = web_env
    else:
        web_env = web_copy['environment']
    _strip_feishu_env_keys(web_env, values=values, provenance=provenance)
    return cleaned


def _disabled_web_secret_keys(source, values, provenance=None):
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
    is_external = isinstance(values, dict) and values.get('database.mode') == 'external'
    feishu_explicit_off = _is_feishu_explicitly_disabled(values, provenance=provenance)
    if is_external:
        feishu_active = bool(values.get('megaui.feishu.enabled'))
    else:
        feishu_active = (not feishu_explicit_off) and (
            bool(values.get('megaui.feishu.enabled'))
            or (str(src.get('AUTH_PROVIDER') or '').strip().lower() == 'feishu')
        )
    if (is_full_web_env or feishu_explicit_off or is_external) and not feishu_active:
        disabled.update(('FEISHU_APP_ID', 'FEISHU_APP_SECRET', 'ENTERPRISE_OTP_HMAC_KEY'))
    sms_explicit_off = isinstance(values, dict) and ('megaui.sms.enabled' in values) and (not values.get('megaui.sms.enabled'))
    sms_active = bool(values.get('megaui.sms.enabled')) or (
        str(src.get('SMS_ENABLED') or '').strip().lower() == 'true'
    )
    if not _has_explicit('SMS_AUTH_TOKEN', 'megaui.sms.auth_token') and (
        sms_explicit_off or (is_full_web_env and not sms_active)
    ):
        disabled.add('SMS_AUTH_TOKEN')
    return disabled


def _will_adopt_generation(root, mode='megaui', values=None):
    """True only for first adoption: incomplete generation with saved or legacy evidence."""
    root = Path(root)
    values = values or {}
    if values.get('database.mode') == 'external' or not root.exists():
        return False
    ignore_files = {item.strip() for item in (values.get('_ignore_legacy_files') or '').split(',') if item.strip()}
    saved = saved_values(root)
    if saved and generation_complete(root, mode, ignore_files=ignore_files):
        return False
    existing = retained(values.get('paths.postgres_dir')) or retained(values.get('paths.rustfs_dir'))
    try:
        existing = existing or inspect_volumes(root.name)
    except Refusal:
        pass
    return bool(saved) or _should_adopt_legacy(root, existing=existing, ignore_files=ignore_files)


def _resolve_web_secrets(root, model, env, values, provenance=None):
    root = Path(root)
    env_copy = {name: dict(data) for name, data in env.items()}
    if 'megaui-next' not in env_copy:
        return env_copy
    web = env_copy['megaui-next']
    source = ((model.get('services') or {}).get('megaui-next') or {}).get('environment') or {}
    disabled = _disabled_web_secret_keys(source, values, provenance=provenance)
    is_external = values.get('database.mode') == 'external'
    saved_web = saved_values(root, validate_dsns=not is_external) if (root.exists() and (root / 'megaui-next.env').exists()) else {}
    # Confine Compose-vs-verified WEB_SECRETS refusal to first adoption only.
    will_adopt = _will_adopt_generation(root, 'megaui', values)
    strict_conflict = bool(values.get('_strict_web_conflict')) or will_adopt
    for key, option in WEB_SECRETS.items():
        if key in disabled:
            web.pop(key, None)
            continue
        # Compose config emits literal dollar signs as pairs for re-interpolation.
        opt_val = values.get(option)
        model_val = (source.get(key) or '').replace('$$', '$')
        resolved = web.get(key) or saved_web.get(option)
        if key == 'ENTERPRISE_OTP_HMAC_KEY' and not strict_conflict and model_val:
            otp_file = root / 'private' / 'ENTERPRISE_OTP_HMAC_KEY'
            if os.path.lexists(otp_file):
                live_otp = read_private(otp_file).strip()
                if live_otp and model_val == live_otp:
                    web[key] = checked(model_val)
                    continue
        if opt_val:
            if model_val and model_val != opt_val and strict_conflict:
                raise Refusal('CREDENTIAL_CONFLICT')
            web[key] = checked(opt_val)
        elif model_val:
            if resolved and model_val != resolved and strict_conflict:
                raise Refusal('CREDENTIAL_CONFLICT')
            web[key] = checked(model_val)
        elif resolved:
            web[key] = checked(resolved)
    return env_copy


def _sanitize_legacy_gateway_json(gw_path, root):
    gw_path = Path(gw_path)
    root = Path(root)
    if not os.path.lexists(gw_path):
        return None
    if gw_path.is_symlink():
        raise Refusal('UNSAFE_CREDENTIAL_FILE')
    gw_text = read_private(gw_path)
    items = list(_compose_layer_items(gw_text, allow_base_defaults=False, root=root, resolve_env_files=True))
    if not any(key in SERVICE_KEYS for _svc, key, _val, _is_raw in items):
        return None
    doc = _parse_json_compose(gw_text)
    clean_doc = copy.deepcopy(doc)
    for svc_name, spec in list(clean_doc.get('services', {}).items()):
        norm_svc = 'megaui-next' if svc_name == 'website-next' else svc_name
        env = spec.get('environment')
        if isinstance(env, dict):
            kept = {k: v for k, v in env.items() if k not in SERVICE_KEYS}
            if kept:
                spec['environment'] = kept
            else:
                spec.pop('environment', None)
        elif isinstance(env, list):
            kept = []
            for entry in env:
                if not isinstance(entry, str) or '=' not in entry:
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                k, _v = entry.split('=', 1)
                if k not in SERVICE_KEYS:
                    kept.append(entry)
            if kept:
                spec['environment'] = kept
            else:
                spec.pop('environment', None)
        ef_val = spec.get('env_file')
        if ef_val is not None:
            ef_list = [ef_val] if isinstance(ef_val, str) else ef_val
            kept_ef = []
            for entry in ef_list:
                entries = _resolve_env_file_specs([entry], root=root, norm_svc=norm_svc)
                has_cred = any(k in SERVICE_KEYS for _cand, _req, pairs, _fmt in entries for k in pairs)
                has_non_cred = any(k not in SERVICE_KEYS for _cand, _req, pairs, _fmt in entries for k in pairs)
                if has_cred and has_non_cred:
                    raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
                if not has_cred:
                    kept_ef.append(entry)
            if kept_ef:
                spec['env_file'] = kept_ef[0] if (isinstance(ef_val, str) and len(kept_ef) == 1) else kept_ef
            else:
                spec.pop('env_file', None)
    clean_text = json.dumps(clean_doc, ensure_ascii=False, indent=2) + '\n'
    remaining = list(_compose_layer_items(clean_text, allow_base_defaults=False, root=root, resolve_env_files=True))
    if any(key in SERVICE_KEYS for _svc, key, _val, _is_raw in remaining):
        raise Refusal('UNSUPPORTED_LEGACY_FORMAT')
    return clean_text


def _rollback_tx_state(root, *, root_existed, publish_succeeded, prev_envs, prev_gen,
                       extra_files, adopted, exc):
    rollback_errors = []
    for path, prev_content, mode_bits in extra_files:
        try:
            if prev_content is None:
                path.unlink(missing_ok=True)
            else:
                _restore_file(path, prev_content, mode_bits)
        except BaseException:
            rollback_errors.append(path.name)
    if publish_succeeded:
        for svc, prev_text in prev_envs.items():
            svc_path = root / (svc + '.env')
            try:
                if prev_text is None:
                    svc_path.unlink(missing_ok=True)
                else:
                    _restore_file(svc_path, prev_text, 0o600)
            except BaseException:
                rollback_errors.append(svc_path.name)
    gen_path = root / GENERATION_FILE
    if os.path.lexists(root):
        if publish_succeeded:
            if not rollback_errors:
                try:
                    sync_dir(root)
                    if prev_gen is None:
                        gen_path.unlink(missing_ok=True)
                    else:
                        _restore_file(gen_path, prev_gen, 0o600)
                    sync_dir(root)
                except BaseException:
                    rollback_errors.append(GENERATION_FILE)
            if rollback_errors:
                prev_doc = _read_generation(root)
                prev_files = (
                    list(prev_doc.get('files') or [])
                    if isinstance(prev_doc, dict) and isinstance(prev_doc.get('files'), list)
                    else []
                )
                incomplete_files = sorted(set(prev_files) | {f'{svc}.env' for svc in prev_envs})
                try:
                    fail_doc = {
                        'version': 1,
                        'complete': False,
                        'files': incomplete_files,
                        'rollback_failed': True,
                        'failed_files': sorted(set(rollback_errors)),
                    }
                    if adopted is not None:
                        fail_doc['adopted'] = bool(adopted)
                    atomic_write(gen_path, json.dumps(fail_doc) + '\n')
                except BaseException:
                    pass
                print(f'credential rollback failed for: {", ".join(sorted(set(rollback_errors)))}', file=sys.stderr)
                raise Refusal('ROLLBACK_FAILED') from exc
        else:
            if rollback_errors:
                prev_doc = _read_generation(root)
                prev_files = (
                    list(prev_doc.get('files') or [])
                    if isinstance(prev_doc, dict) and isinstance(prev_doc.get('files'), list)
                    else []
                )
                try:
                    fail_doc = {
                        'version': 1,
                        'complete': False,
                        'files': prev_files,
                        'rollback_failed': True,
                        'failed_files': sorted(set(rollback_errors)),
                    }
                    if adopted is not None:
                        fail_doc['adopted'] = bool(adopted)
                    atomic_write(gen_path, json.dumps(fail_doc) + '\n')
                except BaseException:
                    pass
                raise Refusal('ROLLBACK_FAILED') from exc
            try:
                sync_dir(root)
            except BaseException:
                pass
        if not rollback_errors and not root_existed:
            try:
                root.rmdir()
            except BaseException:
                pass
    raise exc


def _publish_with_gateway_tx(root, env, *, retire=(), adopted=None, gateway_text=None,
                             push_token_text=None, retire_files=()):
    root = Path(root)
    retire_list = [Path(p) for p in (retire_files or ())]
    if gateway_text is None and push_token_text is None and not retire_list:
        return publish(root, env, retire=retire, adopted=adopted)
    gw_path = root / 'gateway.json'
    push_path = root / 'push-token'
    root_existed = os.path.lexists(root)
    extra_files = []
    if gateway_text is not None:
        _assert_safe_path(gw_path)
        prev_gw = read_private_bytes(gw_path) if (root_existed and os.path.lexists(gw_path)) else None
        extra_files.append((gw_path, prev_gw, 0o600))
    if push_token_text is not None:
        _assert_safe_path(push_path)
        prev_push = read_private_bytes(push_path) if (root_existed and os.path.lexists(push_path)) else None
        extra_files.append((push_path, prev_push, 0o600))
    for rpath in retire_list:
        _assert_safe_path(rpath)
        if root_existed and os.path.lexists(rpath):
            prev_r = read_regular_bytes(rpath)
            prev_mode = stat.S_IMODE(rpath.lstat().st_mode)
            extra_files.append((rpath, prev_r, prev_mode))
    prev_envs = {}
    for svc in sorted(set(env) | set(retire)):
        svc_path = root / (svc + '.env')
        _assert_safe_path(svc_path)
        prev_envs[svc] = read_private_bytes(svc_path) if (root_existed and os.path.lexists(svc_path)) else None
    gen_path = root / GENERATION_FILE
    prev_gen = read_private_bytes(gen_path) if (root_existed and os.path.lexists(gen_path)) else None
    publish_succeeded = False
    try:
        publish(root, env, retire=retire, adopted=adopted, mark_complete=False)
        publish_succeeded = True
        if gateway_text is not None:
            atomic_write(gw_path, gateway_text)
        if push_token_text is not None:
            atomic_write(push_path, push_token_text)
        for rpath in retire_list:
            rpath.unlink(missing_ok=True)
        sync_dir(root)
        _mark_generation_complete(root)
    except BaseException as exc:
        _rollback_tx_state(
            root,
            root_existed=root_existed,
            publish_succeeded=publish_succeeded,
            prev_envs=prev_envs,
            prev_gen=prev_gen,
            extra_files=extra_files,
            adopted=adopted,
            exc=exc,
        )


def _commit_model_tx(root, model, env, values, dest=None, *, retire=(), publish_all=False,
                     check_project_label=True, adopted=None, gateway_text=None, push_token_text=None,
                     retire_files=(), resolve_web=True, provenance=None):
    root = Path(root)
    target_compose = Path(dest) if dest is not None else (root / 'deploy-local.compose.yml')
    model_for_render = model
    if resolve_web:
        env_copy = _resolve_web_secrets(root, model, env, values, provenance=provenance)
        is_external = isinstance(values, dict) and values.get('database.mode') == 'external'
        if (is_external and not values.get('megaui.feishu.enabled')) or _is_feishu_explicitly_disabled(values, provenance=provenance):
            model_for_render = _strip_stale_feishu_provider(model, values, provenance=provenance)
        elif not values.get('megaui.feishu.enabled'):
            # Never carry invalid AUTH_MODE (such as stale "standard") into published compose.
            web_env_cur = ((model_for_render.get('services') or {}).get('megaui-next') or {}).get('environment')
            cur_mode = (
                web_env_cur.get('AUTH_MODE')
                if isinstance(web_env_cur, dict)
                else None
            )
            if cur_mode is not None and str(cur_mode).strip().lower() not in ('', 'legacy', 'enterprise'):
                model_for_render = copy.deepcopy(model_for_render)
                model_for_render['services']['megaui-next']['environment'].pop('AUTH_MODE', None)
    else:
        env_copy = copy.deepcopy(env)
    result = render(root, model_for_render, env_copy, values)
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
        prev_envs[svc] = read_private_bytes(svc_path) if (root_existed and os.path.lexists(svc_path)) else None

    gen_path = root / GENERATION_FILE
    prev_gen = read_private_bytes(gen_path) if (root_existed and os.path.lexists(gen_path)) else None

    prev_compose = None
    prev_compose_mode = 0o600
    if os.path.lexists(target_compose):
        prev_compose = read_regular_bytes(target_compose)
        prev_compose_mode = stat.S_IMODE(target_compose.lstat().st_mode)

    extra_files = [(target_compose, prev_compose, prev_compose_mode)]
    gw_path = root / 'gateway.json'
    if gateway_text is not None:
        _assert_safe_path(gw_path)
        prev_gw = read_private_bytes(gw_path) if (root_existed and os.path.lexists(gw_path)) else None
        extra_files.append((gw_path, prev_gw, 0o600))
    push_path = root / 'push-token'
    if push_token_text is not None:
        _assert_safe_path(push_path)
        prev_push = read_private_bytes(push_path) if (root_existed and os.path.lexists(push_path)) else None
        extra_files.append((push_path, prev_push, 0o600))
    retire_list = [Path(p) for p in (retire_files or ())]
    for rpath in retire_list:
        _assert_safe_path(rpath)
        if root_existed and os.path.lexists(rpath):
            prev_r = read_regular_bytes(rpath)
            prev_mode = stat.S_IMODE(rpath.lstat().st_mode)
            extra_files.append((rpath, prev_r, prev_mode))

    publish_succeeded = False
    try:
        if services_to_publish or services_to_retire:
            publish(root, services_to_publish, retire=services_to_retire, adopted=adopted, mark_complete=False)
        else:
            private_root(root, create=True)
        publish_succeeded = True
        atomic_write(target_compose, compose_text)
        if gateway_text is not None:
            atomic_write(gw_path, gateway_text)
        if push_token_text is not None:
            atomic_write(push_path, push_token_text)
        for rpath in retire_list:
            rpath.unlink(missing_ok=True)
        sync_dir(root)
        if target_compose.parent != root and target_compose.parent.exists():
            sync_dir(target_compose.parent)
        if services_to_publish or services_to_retire:
            _mark_generation_complete(root)
    except BaseException as exc:
        _rollback_tx_state(
            root,
            root_existed=root_existed,
            publish_succeeded=publish_succeeded,
            prev_envs=prev_envs,
            prev_gen=prev_gen,
            extra_files=extra_files,
            adopted=adopted,
            exc=exc,
        )
    return target_compose


def write_model(root, model, env, values, dest=None, *, check_project_label=True, provenance=None):
    return _commit_model_tx(
        root,
        model,
        env,
        values,
        dest=dest,
        publish_all=False,
        check_project_label=check_project_label,
        provenance=provenance,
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
    fresh_empty = _is_fresh_empty_bind(cur, info)
    if not rel_subpath or rel_subpath == '.':
        try:
            return any(cur.iterdir())
        except PermissionError:
            return not fresh_empty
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
        except PermissionError:
            return not fresh_empty
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode):
            raise Refusal('UNSAFE_BIND')
        if not stat.S_ISDIR(info.st_mode):
            return True
    target_path = cur / parts[-1]
    if fresh_empty:
        try:
            target_info = target_path.lstat()
        except FileNotFoundError:
            return False
        except PermissionError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(target_info.st_mode):
            raise Refusal('UNSAFE_BIND')
        if not stat.S_ISDIR(target_info.st_mode):
            return True
        try:
            return any(target_path.iterdir())
        except PermissionError:
            return False
        except OSError:
            return True
    return retained(target_path)


def _volume_spec_retained(vol_spec, rel_subpath=None, *, subpath=None):
    if vol_spec is None:
        return subpath is not None
    if not isinstance(vol_spec, dict):
        return True
    if vol_spec.get('external'):
        return True
    driver = vol_spec.get('driver')
    if driver is not None and (not isinstance(driver, str) or driver not in ('', 'local')):
        return True
    driver_opts = vol_spec.get('driver_opts')
    if driver_opts is None or driver_opts == {}:
        return subpath is not None
    if not isinstance(driver_opts, dict):
        return True
    opts = {str(k).lower(): v for k, v in driver_opts.items()}
    opt_type = str(opts.get('type') or '').strip().lower()
    opt_o = str(opts.get('o') or '').strip().lower()
    o_tokens = {tok.strip() for tok in opt_o.split(',') if tok.strip()}
    device = opts.get('device')
    bind_like = bool(o_tokens & {'bind', 'rbind'})
    if opt_type == 'tmpfs' and not bind_like:
        return subpath is not None
    if opt_type not in ('', 'none') or not bind_like:
        return True
    if not isinstance(device, str) or not device or '\x00' in device:
        return True
    device = _resolve_compose_string(device)
    if opt_type in ('nfs', 'nfs4', 'cifs', 'smb', 'smb3') or device.startswith('//') or ':' in device.split('/', 1)[0]:
        return True
    if not os.path.isabs(device):
        return True
    if subpath is not None:
        # Docker requires the selected directory to exist. Walk each component
        # before appending the service's data path, without following links.
        for part in (None, *subpath.split('/')):
            if part is not None:
                device = os.path.join(device, part)
            try:
                mode = os.lstat(device).st_mode
            except OSError:
                return True
            if stat.S_ISLNK(mode):
                raise Refusal('UNSAFE_BIND')
            if not stat.S_ISDIR(mode):
                return True
    return _retained_bind_target(device, rel_subpath=rel_subpath, missing_root_is_retained=True)


DATA_MOUNT_SERVICES = (
    ('postgres', None),
    ('rustfs', None),
    ('redis', '/data'),
    ('mega2', '/var/lib/mega2'),
)
_STANDARD_CONFIG_TARGET_PREFIXES = ('/etc', '/usr/local/etc', '/run/secrets')


def _normalize_container_path(raw_path):
    if not isinstance(raw_path, str):
        return None
    stripped = raw_path.strip()
    if not stripped:
        return None
    decoded = _resolve_compose_string(stripped)
    norm = posixpath.normpath(decoded)
    while norm.startswith('//'):
        norm = norm[1:]
    return norm if norm.startswith('/') else None


def _service_env_map(svc_spec):
    env_raw = svc_spec.get('environment')
    env_map = {}
    if isinstance(env_raw, dict):
        for k, v in env_raw.items():
            if isinstance(k, str) and v is not None:
                env_map[k] = _resolve_compose_string(str(v))
    elif isinstance(env_raw, list):
        for entry in env_raw:
            if isinstance(entry, str) and '=' in entry:
                k, v = entry.split('=', 1)
                env_map[k] = _resolve_compose_string(v)
    return env_map


def _service_argv(svc_spec):
    tokens = []
    for field in ('entrypoint', 'command'):
        raw = svc_spec.get(field)
        parts = []
        if isinstance(raw, (list, tuple)):
            parts = [str(x) for x in raw if isinstance(x, str)]
        elif isinstance(raw, str) and raw.strip():
            try:
                parts = shlex.split(raw)
            except ValueError:
                parts = raw.split()
        tokens.extend(parts)
        for idx, tok in enumerate(parts[:-1]):
            if tok in ('-c', '-ec', '-lc') and idx > 0 and posixpath.basename(parts[idx - 1]) in ('sh', 'bash', 'dash', 'ash'):
                nested = parts[idx + 1]
                try:
                    tokens.extend(shlex.split(nested))
                except ValueError:
                    tokens.extend(nested.split())
    return tokens


def _redis_bind_mounts(svc_spec):
    mounts = []
    for mount in svc_spec.get('volumes') or []:
        if isinstance(mount, dict):
            if mount.get('type') != 'bind':
                continue
            src = mount.get('source')
            tgt = _normalize_container_path(mount.get('target'))
        elif isinstance(mount, str) and ':' in mount:
            parts = mount.split(':', 2)
            src = parts[0]
            tgt = _normalize_container_path(parts[1] if len(parts) > 1 else '')
            if not src or ('/' not in src and not src.startswith('.')):
                continue
        else:
            continue
        if isinstance(src, str) and src and tgt:
            mounts.append((_resolve_compose_string(src), tgt))
    mounts.sort(key=lambda item: len(item[1]), reverse=True)
    return mounts


_UNREADABLE_CONF = object()


def _read_mounted_container_file(container_path, bind_mounts):
    norm_cpath = _normalize_container_path(container_path)
    if not norm_cpath:
        return None
    for host_src, norm_tgt in bind_mounts:
        if norm_cpath == norm_tgt:
            host_path = Path(host_src)
            rel_parts = ()
        elif norm_tgt == '/' or norm_cpath.startswith(norm_tgt + '/'):
            rel_sub = posixpath.relpath(norm_cpath, norm_tgt)
            rel_parts = Path(rel_sub).parts
            if any(p in ('', '.', '..') for p in rel_parts):
                return None
            host_path = Path(host_src) / rel_sub
        else:
            continue
        cur = Path(host_src)
        try:
            cur_info = cur.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            return _UNREADABLE_CONF
        if stat.S_ISLNK(cur_info.st_mode):
            raise Refusal('UNSAFE_BIND')
        for part in rel_parts:
            cur = cur / part
            try:
                cur_info = cur.lstat()
            except FileNotFoundError:
                return None
            except OSError:
                return _UNREADABLE_CONF
            if stat.S_ISLNK(cur_info.st_mode):
                raise Refusal('UNSAFE_BIND')
        if not stat.S_ISREG(cur_info.st_mode) or cur_info.st_size > MAX_CREDENTIAL_FILE_BYTES:
            return None
        try:
            with open(host_path, 'r', encoding='utf-8', errors='replace') as fh:
                return fh.read()
        except OSError:
            return _UNREADABLE_CONF
    return None


def _parse_redis_conf_paths(conf_path, bind_mounts, working_dir='/data', *, _seen=None, _depth=0):
    if _seen is None:
        _seen = set()
    norm_conf = _normalize_container_path(conf_path)
    if not norm_conf or norm_conf in _seen or _depth > 8:
        return []
    _seen.add(norm_conf)
    text = _read_mounted_container_file(norm_conf, bind_mounts)
    if text is None:
        return []
    if text is _UNREADABLE_CONF:
        return [posixpath.dirname(norm_conf)]
    found_dirs = []
    cur_dir = None
    extra_subpaths = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        try:
            parts = shlex.split(stripped, comments=True)
        except ValueError:
            parts = stripped.split()
        if not parts:
            continue
        key = parts[0].lower()
        if key == 'dir' and len(parts) >= 2:
            raw_dir = parts[1]
            if raw_dir.startswith('/'):
                norm_dir = _normalize_container_path(raw_dir)
                if norm_dir:
                    cur_dir = norm_dir
                    found_dirs.append(norm_dir)
            else:
                for base in (working_dir or '/data', '/data', posixpath.dirname(norm_conf)):
                    norm_base = _normalize_container_path(base)
                    if norm_base:
                        joined = posixpath.normpath(posixpath.join(norm_base, raw_dir))
                        if joined.startswith('/'):
                            found_dirs.append(joined)
                            if cur_dir is None:
                                cur_dir = joined
        elif key in ('dbfilename', 'appenddirname', 'appendfilename') and len(parts) >= 2:
            raw_target = parts[1]
            if '/' in raw_target:
                extra_subpaths.append(raw_target)
        elif key == 'include' and len(parts) >= 2:
            inc_raw = parts[1]
            inc_path = inc_raw if inc_raw.startswith('/') else posixpath.join(posixpath.dirname(norm_conf), inc_raw)
            inc_dirs = _parse_redis_conf_paths(
                inc_path, bind_mounts, working_dir=working_dir, _seen=_seen, _depth=_depth + 1
            )
            if inc_dirs:
                found_dirs.extend(inc_dirs)
            else:
                found_dirs.append(posixpath.dirname(norm_conf))
    for rel_item in extra_subpaths:
        if rel_item.startswith('/'):
            parent = _normalize_container_path(posixpath.dirname(rel_item))
            if parent:
                found_dirs.append(parent)
        else:
            base = cur_dir or _normalize_container_path(working_dir) or '/data'
            parent = posixpath.normpath(posixpath.join(base, posixpath.dirname(rel_item)))
            if parent.startswith('/'):
                found_dirs.append(parent)
    return found_dirs


def _service_data_prefixes(service, svc_spec):
    default_prefix = dict(DATA_MOUNT_SERVICES).get(service)
    if default_prefix is None:
        return None
    prefixes = [default_prefix]
    if service == 'mega2':
        env_map = _service_env_map(svc_spec)
        base_dir = _normalize_container_path(env_map.get('MEGA_BASE_DIR'))
        if base_dir and base_dir not in prefixes:
            prefixes.append(base_dir)
    elif service == 'redis':
        argv = _service_argv(svc_spec)
        conf_candidates = []
        idx = 0
        while idx < len(argv):
            tok = argv[idx]
            raw_dir = None
            if tok == '--dir' and idx + 1 < len(argv):
                raw_dir = argv[idx + 1]
                idx += 2
            elif tok.startswith('--dir='):
                raw_dir = tok.split('=', 1)[1]
                idx += 1
            else:
                if tok.startswith('/') and not tok.startswith('/usr/local/bin/') and not tok.startswith('/usr/bin/'):
                    conf_candidates.append(tok)
                idx += 1
            norm_dir = _normalize_container_path(raw_dir) if raw_dir else None
            if norm_dir and norm_dir not in prefixes:
                prefixes.append(norm_dir)
        bind_mounts = _redis_bind_mounts(svc_spec)
        if bind_mounts:
            for default_conf in ('/etc/redis/redis.conf', '/usr/local/etc/redis/redis.conf'):
                if default_conf not in conf_candidates:
                    conf_candidates.append(default_conf)
            work_dir = _normalize_container_path(svc_spec.get('working_dir')) or '/data'
            for conf_cand in conf_candidates:
                for p in _parse_redis_conf_paths(conf_cand, bind_mounts, working_dir=work_dir):
                    if p not in prefixes:
                        prefixes.append(p)
    return tuple(prefixes)


def _is_standard_config_target(raw_target):
    norm_tgt = _normalize_container_path(raw_target)
    if not norm_tgt:
        return False
    return any(norm_tgt == pref or norm_tgt.startswith(pref + '/') for pref in _STANDARD_CONFIG_TARGET_PREFIXES)


def _is_regular_config_file_bind(src, target):
    if not isinstance(src, str) or not src or not _is_standard_config_target(target):
        return False
    p = Path(src)
    if not os.path.lexists(p):
        return False
    if p.is_symlink():
        raise Refusal('UNSAFE_BIND')
    return p.is_file()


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


def configure_binds(model, values, *, include_postgres=True):
    bindings = {'postgres': ('postgres', '/var/lib/postgresql'), 'rustfs': ('rustfs', '/data'),
                'redis': ('redis', '/data'), 'mega2': ('mega2_data', '/var/lib/mega2')}
    for name, (key, target) in bindings.items():
        if name == 'postgres' and (not include_postgres or values.get('database.mode') == 'external' or values.get('database.external_mega2_url')):
            continue
        source = values.get('paths.' + key + '_dir')
        if not source or name not in model['services']:
            continue
        mounts = model['services'][name].setdefault('volumes', [])
        norm_mounts = [_normalize_compose_volume_entry(m) for m in mounts]
        mounts[:] = [m for m in norm_mounts if not (isinstance(m, dict) and m.get('target') == target)]
        mounts.append({'type': 'bind', 'source': str(Path(source).absolute()), 'target': target})


def _is_mega2_config_file_bind(service, src, target, data_prefixes=('/var/lib/mega2',)):
    if service == 'nginx' and isinstance(src, str) and src:
        return (not Path(src).is_symlink()
                and target in ('/etc/nginx/conf.d/default.conf', '/etc/nginx/nginx.conf', '/etc/mega-tls'))
    if service != 'mega2' or not isinstance(src, str) or not src:
        return False
    p = Path(src)
    if os.path.lexists(p):
        if p.is_symlink():
            raise Refusal('UNSAFE_BIND')
        if p.is_dir():
            return False
    if target in ('/etc/mega2/config.gateway.toml', '/run/secrets/mega2-push-token'):
        return True
    norm_tgt = _normalize_container_path(target)
    under_data = bool(
        norm_tgt
        and any(norm_tgt == pref or norm_tgt.startswith(pref + '/') for pref in data_prefixes)
    )
    return os.path.lexists(p) and not p.is_symlink() and p.is_file() and not under_data


def _mount_subpaths_to_check(service, src, tgt, is_ro, target_prefixes, has_prefix_filter, *, strict_config=False, external_mode=False):
    if target_prefixes is not None:
        matched_subpaths = []
        for pref in target_prefixes:
            matched, rel_subpath = _mount_rel_subpath(tgt, pref)
            if matched:
                matched_subpaths.append(rel_subpath)
        if matched_subpaths:
            return matched_subpaths
        if is_ro or _is_mega2_config_file_bind(service, src, tgt, data_prefixes=target_prefixes):
            return None
        if _is_standard_config_target(tgt):
            if _is_regular_config_file_bind(src, tgt) or not strict_config:
                return None
        return [None]
    if not has_prefix_filter and is_ro:
        return None
    if not has_prefix_filter and (not external_mode or service != 'nginx') and _is_regular_config_file_bind(src, tgt):
        return None
    return [None]


def retained_mounts(model, values=None, *, strict_config=False, excluded_services=None):
    vals = values or {}
    if not isinstance(model, dict):
        return False
    excluded = (
        _excluded_external_services(vals)
        if excluded_services is None
        else frozenset(excluded_services)
    )
    exclude_pg = bool(excluded or vals.get('database.mode') == 'external' or vals.get('database.external_mega2_url'))
    if exclude_pg and not excluded:
        excluded = frozenset({'postgres'})
    top_volumes = model.get('volumes') or {}
    if not isinstance(top_volumes, dict):
        return True
    # Inspect referenced volumes at their effective data paths. Preserve the
    # whole-volume check for declarations without a matching data mount.
    unchecked = {
        vol_key
        for vol_key, vol_spec in top_volumes.items()
        if not _is_installer_private_volume(model, vol_key, vol_spec)
    }
    if exclude_pg:
        active_logical = set()
        active_physical = set()
        excluded_sources = set()
        for svc_name, svc in (model.get('services') or {}).items():
            refs = _service_volume_sources(svc)
            if svc_name in excluded:
                excluded_sources.update(refs)
                continue
            active_logical.update(refs)
            for src in refs:
                active_physical.update(_resolve_volume_names('', src, top_volumes))
        for vol_key in top_volumes:
            vol_phys = _resolve_volume_names('', vol_key, top_volumes)
            is_excluded_only = (
                vol_key not in active_logical
                and not (vol_phys & active_physical)
                and (vol_key in ('postgres', 'mega2-postgres') or vol_key in excluded_sources)
            )
            if is_excluded_only:
                unchecked.discard(vol_key)
    data_prefixes = dict(DATA_MOUNT_SERVICES)
    for service, svc_spec in (model.get('services') or {}).items():
        if service in excluded:
            continue
        if not isinstance(svc_spec, dict):
            continue
        has_prefix_filter = service in data_prefixes
        target_prefixes = _service_data_prefixes(service, svc_spec)
        for mount in svc_spec.get('volumes') or []:
            if isinstance(mount, dict):
                tgt = str(mount.get('target') or '')
                is_ro = bool(mount.get('read_only', False))
                mtype = mount.get('type')
                src = mount.get('source')
                options = mount.get('volume', {})
                if not isinstance(options, dict):
                    return True
                subpath = None
                if 'subpath' in options:
                    raw = options['subpath']
                    if mtype != 'volume' or not isinstance(src, str) or not src or not isinstance(raw, str):
                        return True
                    subpath = _resolve_compose_string(raw)
                    if ('\\' in subpath or any(ord(c) < 32 or ord(c) == 127 for c in subpath)
                            or any(not part.strip() or part in ('.', '..') for part in subpath.split('/'))):
                        return True
                if mtype == 'tmpfs':
                    continue
                subpaths = _mount_subpaths_to_check(
                    service,
                    _resolve_compose_string(src) if isinstance(src, str) and src else src,
                    tgt,
                    is_ro,
                    target_prefixes,
                    has_prefix_filter,
                    strict_config=strict_config,
                    external_mode=exclude_pg,
                )
                if subpaths is None:
                    continue
                if mtype == 'bind':
                    if target_prefixes is None and _is_mega2_config_file_bind(service, src, tgt):
                        continue
                    for rel_subpath in subpaths:
                        if not src or _retained_bind_target(_resolve_compose_string(src), rel_subpath=rel_subpath):
                            return True
                elif mtype == 'volume':
                    if isinstance(src, str) and src:
                        decoded_src = _resolve_compose_string(src)
                        vol_key = decoded_src if decoded_src in top_volumes else decoded_src.strip()
                        if subpath is not None and vol_key not in top_volumes:
                            return True
                        for rel_subpath in subpaths:
                            unchecked.discard(vol_key)
                            if vol_key in top_volumes and _volume_spec_retained(
                                    top_volumes[vol_key], rel_subpath=rel_subpath, subpath=subpath):
                                return True
                elif mtype in ('npipe', 'cluster', 'image'):
                    return True
                elif src:
                    for rel_subpath in subpaths:
                        if _retained_bind_target(_resolve_compose_string(src), rel_subpath=rel_subpath):
                            return True
            elif isinstance(mount, str) and ':' in mount:
                parts = mount.split(':', 2)
                src = parts[0]
                tgt = parts[1] if len(parts) > 1 else ''
                opts = {tok.strip().lower() for tok in (parts[2].split(',') if len(parts) > 2 else ()) if tok.strip()}
                is_ro = ('ro' in opts and 'rw' not in opts)
                if not src:
                    subpaths = _mount_subpaths_to_check(
                        service, src, tgt, is_ro, target_prefixes, has_prefix_filter, strict_config=strict_config,
                        external_mode=exclude_pg,
                    )
                    if subpaths is not None:
                        return True
                    continue
                decoded_src = _resolve_compose_string(src)
                subpaths = _mount_subpaths_to_check(
                    service, decoded_src, tgt, is_ro, target_prefixes, has_prefix_filter, strict_config=strict_config,
                    external_mode=exclude_pg,
                )
                if subpaths is None:
                    continue
                if target_prefixes is None and _is_mega2_config_file_bind(service, decoded_src, tgt):
                    continue
                if '/' in decoded_src or decoded_src.startswith('.'):
                    for rel_subpath in subpaths:
                        if _retained_bind_target(decoded_src, rel_subpath=rel_subpath):
                            return True
                elif src in top_volumes or decoded_src in top_volumes:
                    vol_key = src if src in top_volumes else decoded_src
                    for rel_subpath in subpaths:
                        unchecked.discard(vol_key)
                        if _volume_spec_retained(top_volumes[vol_key], rel_subpath=rel_subpath):
                            return True
    return any(_volume_spec_retained(spec) for key, spec in top_volumes.items() if key in unchecked)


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
            if _is_installer_private_volume(model, vol_key, vol_spec):
                continue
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
                        if _is_installer_private_volume(model, vol_key, vol_spec):
                            continue
                        if mount.get('external') or (isinstance(vol_spec, dict) and vol_spec.get('external')):
                            name = _external_spec_name(vol_key, vol_spec)
                            if name:
                                names.add(name)
                elif isinstance(mount, str) and ':' in mount:
                    src = mount.split(':', 1)[0]
                    if isinstance(top_volumes, dict) and src in top_volumes:
                        vol_spec = top_volumes[src]
                        if _is_installer_private_volume(model, src, vol_spec):
                            continue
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
    retire = (MANAGED_ENV_SERVICES | set(RETIRED_MEGAUI_ALIASES)) - set(env)
    _commit_model_tx(
        stage_path,
        model,
        env,
        values,
        dest=dest,
        retire=retire,
        publish_all=True,
        check_project_label=False,
        adopted=False,
    )


def check_wiped(args):
    if not args or len(args) > 2:
        raise Refusal('UNKNOWN_ARGUMENT')
    project = args[0]
    model = json.loads(read_regular_text(args[1])) if len(args) == 2 and args[1] else None
    if inspect_volumes(project, model=model):
        raise Refusal('UNMANAGED_VOLUME')


def _resolve_deployed_compose_source(vals):
    if vals.get('compose.file') or not vals.get('deployment.deploy_dir'):
        return None
    platform = 'linux' if vals.get('deployment.platform') == 'linux' else 'macos-orbstack'
    default_name = platform + '-' + vals.get('deployment.mode', 'storage-only') + '-compose.yml'
    in_deploy = Path(vals['deployment.deploy_dir']).expanduser().absolute() / default_name
    return str(in_deploy) if in_deploy.is_file() else None


def _resolve_compose_source(vals):
    source = vals.get('compose.file') or ''
    if not source:
        platform = 'linux' if vals.get('deployment.platform') == 'linux' else 'macos-orbstack'
        source = platform + '-' + vals.get('deployment.mode', 'storage-only') + '-compose.yml'
        deploy_dir = vals.get('deployment.deploy_dir')
        if deploy_dir:
            in_deploy = Path(deploy_dir).expanduser().absolute() / source
            if not Path(source).is_file() and in_deploy.is_file():
                source = str(in_deploy)
    return source


def _legacy_overlay_model(root, project, values, overlay):
    """Inspect the original storage layout before applying any requested binds."""
    try:
        text = read_regular_text(overlay)
        declared, _, _ = _parse_compose_layers(text, preserve_service_aliases=True)
        if not declared:
            raise Refusal('ROTATION_REQUIRED')
        gateway = root / 'gateway.json'
        gateway_doc = _parse_json_compose(read_private(gateway)) if os.path.lexists(gateway) else None
        base = _resolve_base_compose(root, values.get('deployment.mode'), text, gateway_doc)
        if base is None:
            # A fresh CLI regeneration can use the selected stock template even
            # when the project has no downloaded copy. Ambiguity raises above.
            base = _resolve_compose_source(values)
            if Path(base).resolve() == overlay.resolve():
                raise Refusal('ROTATION_REQUIRED')
        merged = _parse_json_compose(quiet([
            'docker', 'compose', '-p', project, '-f', str(base), '-f', str(overlay),
            'config', '--format', 'json',
        ]))
        services = merged['services']
        if not set(CORE_SERVICES).union(declared).issubset(services) or not all(
            isinstance(spec, dict) and (spec.get('image') or spec.get('build'))
            for spec in services.values()
        ):
            raise Refusal('ROTATION_REQUIRED')
        if inspect_model_storage(project, merged, values):
            raise Refusal('ROTATION_REQUIRED')
    except Refusal as exc:
        if exc.code not in ('PROBE_FAILED', 'LEGACY_CREDENTIAL_MISSING', 'UNSUPPORTED_LEGACY_FORMAT'):
            raise
        raise Refusal('ROTATION_REQUIRED') from exc
    return merged


def _resolve_cli_local_endpoint(root, project, values, provenance, *, load_default_model=True, fallback_addr=None,
                                on_resume=False):
    caller_compose_override = provenance.get('compose.file', 'default') not in ('default', 'saved')
    caller_platform_override = provenance.get('deployment.platform', 'default') not in ('default', 'saved')
    caller_compose_or_platform_override = caller_compose_override or caller_platform_override
    caller_port_override = provenance.get('ports.postgres', 'default') not in ('default', 'saved')
    explicit_compose = provenance.get('compose.file', 'default') != 'default'
    has_pg_override = provenance.get('paths.postgres_dir') not in (None, 'default', 'saved')
    has_port_override = provenance.get('ports.postgres', 'default') != 'default'
    saved_compose = root / 'deploy-local.compose.yml'
    saved_model = None
    if os.path.lexists(saved_compose):
        _assert_safe_path(saved_compose)
        try:
            saved_model = json.loads(quiet(['docker', 'compose', '-p', project, '-f', str(saved_compose), 'config', '--format', 'json']))
        except Refusal as exc:
            if (exc.code != 'PROBE_FAILED' or on_resume or _has_pending_wal(root)
                    or os.path.lexists(root / GENERATION_FILE) or any(root.glob('*.env'))):
                raise
            saved_model = _legacy_overlay_model(root, project, values, saved_compose)
    check_storage_override = (
        (caller_compose_override or has_pg_override)
        if on_resume
        else (explicit_compose or has_pg_override)
    )
    has_compose_override = (
        caller_compose_or_platform_override
        if on_resume
        else (explicit_compose or provenance.get('deployment.platform', 'default') != 'default')
    )
    model = None
    raw_model = None
    source = None
    default_addr = None
    if load_default_model or has_compose_override or has_pg_override:
        source = _resolve_compose_source(values)
        raw_model = json.loads(quiet(['docker', 'compose', '-p', project, '-f', source, 'config', '--format', 'json']))
        model = copy.deepcopy(raw_model)
        include_pg_bind = (provenance.get('paths.postgres_dir') != 'saved') or (not caller_compose_override)
        configure_binds(model, values, include_postgres=include_pg_bind)
        default_addr = _model_pg_address(model) or 'postgres:5432'
        if has_port_override and values.get('deployment.platform') == 'linux':
            parsed_def = _parse_loopback_endpoint(default_addr)
            if parsed_def is not None:
                default_addr = f"{parsed_def[0]}:{int(values['ports.postgres'])}"
    live_rotation_target = (
        on_resume
        or _has_pending_wal(root)
        or retained_pg_bind(
            root,
            values,
            model=model,
            saved_model=saved_model,
            allow_path_fallback=(provenance.get('paths.postgres_dir') != 'saved'),
        )
    )
    saved_addr = _model_pg_address(saved_model)
    saved_published = _model_host_pg_published_addresses(saved_model)
    if saved_published is not None and live_rotation_target:
        if saved_addr and not _host_endpoints_compatible(saved_addr, saved_published):
            raise Refusal('CREDENTIAL_CONFLICT')
    if saved_addr:
        saved_loop = _parse_loopback_endpoint(saved_addr)
        default_loop = _parse_loopback_endpoint(default_addr)
        if has_compose_override:
            if default_addr != saved_addr:
                if (
                    not live_rotation_target
                    and not explicit_compose
                    and not has_port_override
                    and saved_loop is not None
                    and default_loop is not None
                ):
                    address = saved_addr
                elif live_rotation_target or not (
                    has_port_override
                    and values.get('deployment.platform') == 'linux'
                    and default_loop is not None
                ):
                    raise Refusal('CREDENTIAL_CONFLICT')
                else:
                    address = default_addr
            else:
                address = default_addr
        elif caller_port_override if on_resume else has_port_override:
            if saved_loop is not None:
                caller_port = int(values['ports.postgres'])
                intended = f"{saved_loop[0]}:{caller_port}"
                if caller_port != saved_loop[1] and live_rotation_target:
                    raise Refusal('CREDENTIAL_CONFLICT')
                address = intended
            else:
                address = saved_addr
        else:
            address = saved_addr
    elif on_resume and fallback_addr and not caller_compose_or_platform_override and not caller_port_override:
        address = fallback_addr
    elif default_addr is not None:
        address = default_addr
    elif has_port_override and fallback_addr is not None:
        fb_loop = _parse_loopback_endpoint(fallback_addr)
        if fb_loop is not None:
            caller_port = int(values['ports.postgres'])
            intended = f"{fb_loop[0]}:{caller_port}"
            if caller_port != fb_loop[1]:
                raise Refusal('CREDENTIAL_CONFLICT')
            address = intended
        else:
            address = fallback_addr
    else:
        address = fallback_addr
    if saved_published is not None and address and live_rotation_target and not _host_endpoints_compatible(address, saved_published):
        raise Refusal('CREDENTIAL_CONFLICT')
    if check_storage_override and model is not None and saved_model is not None:
        if isinstance((saved_model.get('services') or {}).get('postgres'), dict) or isinstance(
            (model.get('services') or {}).get('postgres'), dict
        ):
            wal_pgdata = None
            if _has_pending_wal(root):
                try:
                    _wal_doc = json.loads(read_private(root / WAL))
                    if isinstance(_wal_doc, dict) and isinstance(_wal_doc.get('pg_bind'), dict):
                        wal_pgdata = _wal_doc['pg_bind'].get('pgdata')
                except (Refusal, OSError, ValueError, json.JSONDecodeError):
                    wal_pgdata = None
            model_status = _classify_pgdata_mount(model, values, project=project, pgdata_hint=wal_pgdata)
            saved_status = _classify_pgdata_mount(saved_model, values, project=project, pgdata_hint=wal_pgdata)
            if model_status in ('unknown', 'ambiguous'):
                raise Refusal('ROTATION_TARGET_CHANGED' if on_resume else 'CREDENTIAL_CONFLICT')
            model_pg = _intended_pg_storage(root, values, model=model, project=project, pgdata_hint=wal_pgdata)
            saved_pg = _intended_pg_storage(root, values, saved_model=saved_model, project=project, pgdata_hint=wal_pgdata)
            if model_status != saved_status or not _pg_storage_matches(model_pg, saved_pg):
                raise Refusal('ROTATION_TARGET_CHANGED' if on_resume else 'CREDENTIAL_CONFLICT')
    return model, saved_model, address, raw_model, source


def _snapshot_live_generation(root, compose_path):
    snapshot = {}
    root = Path(root)
    if root.exists():
        for entry in sorted(root.iterdir()):
            if entry.name in MANAGED_ENV_FILENAMES or entry.name in (GENERATION_FILE, FIRST_PUBLISH_TX, WEBSITE_INIT_PENDING):
                snapshot[entry] = read_private_bytes(entry)
    if os.path.lexists(compose_path):
        snapshot[compose_path] = read_regular_bytes(compose_path)
    return snapshot


def _restore_live_generation(root, compose_path, snapshot, *, owned_envs=None):
    root = Path(root)
    gen_path = root / GENERATION_FILE
    gen_snapshot = snapshot.get(gen_path)
    allowed_unlinks = (
        set(owned_envs)
        if owned_envs is not None
        else {f'{name}.env' for name in (MANAGED_ENV_SERVICES | {'mega2-migrator'})}
    )
    prev_stage = getattr(_RESTORE_STAGE_TLS, 'root_and_stage', None)
    _RESTORE_STAGE_TLS.root_and_stage = (os.fspath(_canonical_path(root)), root / RESTORE_STAGE_DIR)
    try:
        if root.exists():
            _cleanup_restore_stage(root)
        # Keep .generation.json incomplete throughout rollback so an interruption
        # or I/O error mid-recovery can never pair a complete marker with partial state.
        if gen_path.exists() or gen_snapshot is not None:
            cur_gen = _read_generation(root)
            if cur_gen is None or cur_gen.get('complete') is not False:
                incomplete_doc = {'version': 1, 'complete': False, 'files': []}
                atomic_write(gen_path, json.dumps(incomplete_doc) + '\n')
        if root.exists():
            for entry in sorted(root.iterdir()):
                if entry == gen_path:
                    continue
                if (entry.name in allowed_unlinks or entry.name in (FIRST_PUBLISH_TX, WEBSITE_INIT_PENDING)) and entry not in snapshot:
                    entry.unlink(missing_ok=True)
        if compose_path not in snapshot and os.path.lexists(compose_path):
            compose_path.unlink(missing_ok=True)
        for path, content in snapshot.items():
            if path == gen_path:
                continue
            atomic_write(path, content)
        if root.exists():
            sync_dir(root)
        if compose_path.parent != root and _canonical_path(compose_path.parent) != _canonical_path(root) and compose_path.parent.exists():
            sync_dir(compose_path.parent)
        if gen_snapshot is not None:
            atomic_write(gen_path, gen_snapshot)
        else:
            gen_path.unlink(missing_ok=True)
        if root.exists():
            _cleanup_restore_stage(root)
            sync_dir(root)
    finally:
        _RESTORE_STAGE_TLS.root_and_stage = prev_stage


def _remove_publish_snaps(root):
    snap_dir = Path(root) / PUBLISH_SNAP_DIR
    if os.path.islink(snap_dir):
        snap_dir.unlink(missing_ok=True)
        return
    if snap_dir.is_dir():
        for item in list(snap_dir.iterdir()):
            if os.path.islink(item) or item.is_file():
                item.unlink(missing_ok=True)
        snap_dir.rmdir()


def _cleanup_dir_entries(root, dirname):
    stage_dir = Path(root) / dirname
    if os.path.islink(stage_dir):
        stage_dir.unlink(missing_ok=True)
        return
    if stage_dir.is_dir():
        with os.scandir(stage_dir) as it:
            entries = [(entry.name, entry.is_symlink(), entry.is_file(follow_symlinks=False)) for entry in it]
        for fname, is_lnk, is_file in entries:
            if is_lnk or is_file:
                _unlink_path(stage_dir / fname)
        stage_dir.rmdir()


def _cleanup_external_stage(root):
    outer = Path(root) / EXTERNAL_STAGE_DIR
    if os.path.islink(outer):
        outer.unlink(missing_ok=True)
        return
    if outer.is_dir():
        _cleanup_publish_live_stage(outer)
        _cleanup_restore_stage(outer)
    _cleanup_dir_entries(root, EXTERNAL_STAGE_DIR)


def _cleanup_publish_live_stage(root):
    _cleanup_dir_entries(root, PUBLISH_LIVE_STAGE_DIR)


def _cleanup_restore_stage(root):
    _cleanup_dir_entries(root, RESTORE_STAGE_DIR)


def _cleanup_committed_publication(root):
    """Idempotently clean recovery evidence AFTER commit without touching published files."""
    root = Path(root)
    _cleanup_restore_stage(root)
    _cleanup_publish_live_stage(root)
    _cleanup_external_stage(root)
    (root / FIRST_PUBLISH_TX).unlink(missing_ok=True)
    (root / PUBLISH_COMPOSE_SNAP).unlink(missing_ok=True)
    _remove_publish_snaps(root)
    sync_dir(root)
    (root / PUBLISH_TX).unlink(missing_ok=True)
    sync_dir(root)


def _validate_otp_rollback_record(otp_rb, *, expected_pub_id=None):
    from . import compose_gen

    if not isinstance(otp_rb, dict):
        raise Refusal('INVALID_PUBLISH_RECORD')
    pub_id = otp_rb.get('publication_id')
    if not isinstance(pub_id, str) or not pub_id:
        raise Refusal('INVALID_PUBLISH_RECORD')
    if expected_pub_id is not None and pub_id != expected_pub_id:
        raise Refusal('INVALID_PUBLISH_RECORD')
    if 'prior_owner' in otp_rb and otp_rb['prior_owner'] is not None:
        if not compose_gen._dl28_valid_otp_owner_doc(otp_rb['prior_owner']):
            raise Refusal('INVALID_PUBLISH_RECORD')
    present = otp_rb.get('present')
    post_sha = otp_rb.get('post_sha256')
    if not isinstance(present, bool) or not isinstance(post_sha, str) or not re.fullmatch(r'[0-9a-f]{64}', post_sha):
        raise Refusal('INVALID_PUBLISH_RECORD')
    if present:
        prior_b64 = otp_rb.get('prior_b64')
        prior_sha = otp_rb.get('prior_sha256')
        if not isinstance(prior_b64, str) or not isinstance(prior_sha, str) or not re.fullmatch(r'[0-9a-f]{64}', prior_sha):
            raise Refusal('INVALID_PUBLISH_RECORD')
        try:
            raw = base64.b64decode(prior_b64.encode('ascii'), validate=True)
        except Exception as exc:
            raise Refusal('INVALID_PUBLISH_RECORD') from exc
        if hashlib.sha256(raw).hexdigest() != prior_sha:
            raise Refusal('INVALID_PUBLISH_RECORD')


def _inspect_external_otp_rollback(root, otp_rollback):
    """Read-only preflight of OTP key bytes and owner metadata for external rollback."""
    from . import compose_gen

    _validate_otp_rollback_record(otp_rollback)
    priv_dir = Path(root) / 'private'
    key_path = priv_dir / 'ENTERPRISE_OTP_HMAC_KEY'
    pub_id = otp_rollback['publication_id']
    prior_owner = otp_rollback.get('prior_owner')
    present = otp_rollback['present']
    prior_sha = otp_rollback.get('prior_sha256')
    post_sha = otp_rollback['post_sha256']
    prior_bytes = base64.b64decode(otp_rollback['prior_b64'].encode('ascii')) if present else None

    if not (priv_dir.exists() or priv_dir.is_symlink()):
        if not present:
            return {'action': 'none'}
        raise Refusal('OTP_GENERATION_MISMATCH', 'External OTP private directory is missing during rollback.')

    cur_owner = compose_gen._dl28_read_otp_owner(priv_dir)
    live_exists = key_path.exists() or key_path.is_symlink()
    live_sha = None
    live_mode = None
    if live_exists:
        info, handle = compose_gen._dl28_open_regular(key_path, binary=True)
        with handle:
            live_raw = handle.read()
        live_sha = hashlib.sha256(live_raw).hexdigest()
        live_mode = stat.S_IMODE(info.st_mode)

    def _owner_matches_prior_or_self():
        if cur_owner == prior_owner:
            return True
        return isinstance(cur_owner, dict) and cur_owner.get('writer_id') == pub_id

    if not present and not live_exists:
        if not _owner_matches_prior_or_self():
            raise Refusal(
                'OTP_GENERATION_MISMATCH',
                'External OTP key is owned by another writer; refusing stale rollback.',
            )
        return {
            'action': 'restore_owner_only',
            'priv_dir': priv_dir,
            'prior_owner': prior_owner,
            'pub_id': pub_id,
        }

    if present and live_exists and live_sha == prior_sha:
        if not _owner_matches_prior_or_self():
            raise Refusal(
                'OTP_GENERATION_MISMATCH',
                'External OTP key is owned by another writer; refusing stale rollback.',
            )
        return {
            'action': 'restore_owner_and_mode',
            'priv_dir': priv_dir,
            'key_path': key_path,
            'live_mode': live_mode,
            'prior_owner': prior_owner,
            'pub_id': pub_id,
        }

    if not live_exists or live_sha != post_sha:
        raise Refusal('OTP_GENERATION_MISMATCH', 'External OTP key changed concurrently; refusing stale rollback.')
    if (
        not isinstance(cur_owner, dict)
        or cur_owner.get('writer_id') != pub_id
        or cur_owner.get('key_sha256') != post_sha
    ):
        raise Refusal(
            'OTP_GENERATION_MISMATCH',
            'External OTP key is owned by another writer; refusing stale rollback.',
        )
    return {
        'action': 'restore_key_and_owner',
        'priv_dir': priv_dir,
        'key_path': key_path,
        'present': present,
        'prior_bytes': prior_bytes,
        'prior_sha': prior_sha,
        'prior_owner': prior_owner,
        'pub_id': pub_id,
    }


def _restore_external_otp_key(root, otp_rollback, *, lock_held=False):
    from . import compose_gen

    _validate_otp_rollback_record(otp_rollback)
    priv_dir = Path(root) / 'private'
    if not (priv_dir.exists() or priv_dir.is_symlink()):
        if not otp_rollback['present']:
            return
        raise Refusal('OTP_GENERATION_MISMATCH', 'External OTP private directory is missing during rollback.')

    try:
        lock_ctx = contextlib.nullcontext() if lock_held else compose_gen._dl28_otp_lock(priv_dir, create=False)
        with lock_ctx:
            plan = _inspect_external_otp_rollback(root, otp_rollback)
            action = plan['action']
            if action == 'none':
                return
            if action == 'restore_owner_only':
                compose_gen._dl28_restore_otp_owner(
                    plan['priv_dir'],
                    plan['prior_owner'],
                    expected_writer_id=plan['pub_id'],
                )
                compose_gen._dl28_fsync_dir(plan['priv_dir'])
                return
            if action == 'restore_owner_and_mode':
                if plan['live_mode'] != 0o600:
                    os.chmod(plan['key_path'], 0o600)
                compose_gen._dl28_restore_otp_owner(
                    plan['priv_dir'],
                    plan['prior_owner'],
                    expected_writer_id=plan['pub_id'],
                )
                compose_gen._dl28_fsync_dir(plan['priv_dir'])
                return
            key_path = plan['key_path']
            if plan['present']:
                compose_gen._dl28_restore_bytes_atomic(key_path, plan['prior_bytes'], 0o600)
                restored_raw = read_private_bytes(key_path)
                if hashlib.sha256(restored_raw).hexdigest() != plan['prior_sha'] or stat.S_IMODE(key_path.lstat().st_mode) != 0o600:
                    raise Refusal('OTP_COMMIT_RECOVERY_FAILED', 'Restored external OTP key verification failed.')
            else:
                key_path.unlink(missing_ok=True)
                compose_gen._dl28_fsync_dir(plan['priv_dir'])
                if key_path.exists() or key_path.is_symlink():
                    raise Refusal('OTP_COMMIT_RECOVERY_FAILED', 'Failed to remove uncommitted external OTP key.')
            compose_gen._dl28_restore_otp_owner(
                plan['priv_dir'],
                plan['prior_owner'],
                expected_writer_id=plan['pub_id'],
            )
            compose_gen._dl28_fsync_dir(plan['priv_dir'])
    except compose_gen.ConfigError as exc:
        raise Refusal(exc.code, getattr(exc, 'message', None), getattr(exc, 'key', None)) from exc


def _assert_committed_live_publication(root, live_compose_path, gen_doc, record, owned_envs):
    """Refuse commit recognition unless the live generation and required files are intact."""
    from . import compose_gen

    root = Path(root)
    if not isinstance(gen_doc, dict) or gen_doc.get('complete') is not True:
        raise Refusal('INVALID_PUBLISH_RECORD')
    files = gen_doc.get('files')
    if (not isinstance(files, list) or not files
            or not all(isinstance(fn, str) and fn in MANAGED_ENV_FILENAMES for fn in files)
            or len(files) != len(set(files))):
        raise Refusal('INVALID_PUBLISH_RECORD', 'Generation file list is not a duplicate-free managed set.')
    expected_env_sha = record.get('expected_env_sha256') if isinstance(record, dict) else None
    modern_post_state = isinstance(record, dict) and 'expected_env_sha256' in record
    if modern_post_state:
        if (not isinstance(expected_env_sha, dict) or not expected_env_sha
                or not all(isinstance(key, str) and isinstance(value, str) and value
                           for key, value in expected_env_sha.items())
                or len(expected_env_sha) != len(set(expected_env_sha))):
            raise Refusal('INVALID_PUBLISH_RECORD', 'Journaled post-publication env digests are malformed.')
        # Retired names may remain in owned_envs. They are not part of the live post-state.
        if set(files) != set(expected_env_sha):
            raise Refusal(
                'INVALID_PUBLISH_RECORD',
                'Generation file set does not exactly match journaled post-state digests.',
            )
        required = list(expected_env_sha)
    else:
        required = list(files)
    compose_path = Path(live_compose_path)
    if (not os.path.lexists(compose_path) or compose_path.is_symlink() or not compose_path.is_file()):
        raise Refusal('INVALID_PUBLISH_RECORD')
    compose_raw = read_private_bytes(compose_path, max_size=8 * 1048576)
    expects_compose_post = modern_post_state or (
        isinstance(record, dict)
        and ('expected_live_compose_sha256' in record or 'expected_live_compose_bytes' in record)
    )
    if expects_compose_post:
        exp_compose_sha = record.get('expected_live_compose_sha256')
        exp_compose_bytes = record.get('expected_live_compose_bytes')
        if (not isinstance(exp_compose_sha, str) or not exp_compose_sha
                or not isinstance(exp_compose_bytes, int) or isinstance(exp_compose_bytes, bool)
                or exp_compose_bytes < 0):
            raise Refusal('INVALID_PUBLISH_RECORD', 'Journaled post-publication compose digest is malformed.')
        if len(compose_raw) != exp_compose_bytes or hashlib.sha256(compose_raw).hexdigest() != exp_compose_sha:
            raise Refusal(
                'INVALID_PUBLISH_RECORD',
                'Committed publication live compose does not match the journaled post-state.',
            )
    env_payloads = {}
    for fn in required:
        env_file = root / fn
        if not os.path.lexists(env_file) or env_file.is_symlink() or not env_file.is_file():
            raise Refusal(
                'INVALID_PUBLISH_RECORD',
                'Committed publication is missing a required live file.',
            )
        raw_env = read_private_bytes(env_file)
        env_payloads[fn] = raw_env
        if modern_post_state:
            if hashlib.sha256(raw_env).hexdigest() != expected_env_sha[fn]:
                raise Refusal(
                    'INVALID_PUBLISH_RECORD',
                    'Committed publication live env does not match the journaled post-state.',
                )
        elif expected_env_sha is not None:
            if (not isinstance(expected_env_sha, dict)
                    or not all(isinstance(key, str) and isinstance(value, str) for key, value in expected_env_sha.items())):
                raise Refusal('INVALID_PUBLISH_RECORD', 'Journaled post-publication env digests are malformed.')
            expected_sha = expected_env_sha.get(fn)
            if expected_sha is None or hashlib.sha256(raw_env).hexdigest() != expected_sha:
                raise Refusal(
                    'INVALID_PUBLISH_RECORD',
                    'Committed publication live env does not match the journaled post-state.',
                )
        elif not raw_env:
            raise Refusal('INVALID_PUBLISH_RECORD', 'Committed publication has an empty live env file.')
    otp_rb = record.get('otp_rollback') if isinstance(record, dict) else None
    expected_otp_sha = record.get('expected_otp_key_sha256') if isinstance(record, dict) else None
    web_otp = None
    if 'megaui-next.env' in env_payloads:
        web_pairs = read_env(root / 'megaui-next.env')
        if 'ENTERPRISE_OTP_HMAC_KEY' in web_pairs:
            web_otp = web_pairs['ENTERPRISE_OTP_HMAC_KEY']
    if modern_post_state and web_otp is not None and expected_otp_sha is None and otp_rb is None:
        raise Refusal(
            'INVALID_PUBLISH_RECORD',
            'Active Feishu publication is missing the journaled OTP key digest.',
        )
    if otp_rb is None and expected_otp_sha is None:
        return
    if expected_otp_sha is not None and (not isinstance(expected_otp_sha, str) or not expected_otp_sha):
        raise Refusal('INVALID_PUBLISH_RECORD', 'Journaled post-publication OTP digest is malformed.')
    pub_id = record.get('publication_id')
    if otp_rb is not None:
        _validate_otp_rollback_record(otp_rb, expected_pub_id=pub_id)
        if expected_otp_sha is not None and expected_otp_sha != otp_rb.get('post_sha256'):
            raise Refusal(
                'INVALID_PUBLISH_RECORD',
                'Journaled OTP digest does not match the rollback post-state.',
            )
        if expected_otp_sha is None:
            expected_otp_sha = otp_rb.get('post_sha256')
    priv_dir = root / 'private'
    key_path = priv_dir / 'ENTERPRISE_OTP_HMAC_KEY'
    if not (priv_dir.exists() or priv_dir.is_symlink()) or not (key_path.exists() or key_path.is_symlink()):
        raise Refusal('INVALID_PUBLISH_RECORD', 'Committed publication is missing the journaled OTP key.')
    if key_path.is_symlink() or not key_path.is_file():
        raise Refusal('INVALID_PUBLISH_RECORD', 'Committed publication OTP key is not a regular file.')
    key_mode = stat.S_IMODE(key_path.lstat().st_mode)
    if key_mode != 0o600:
        raise Refusal('INVALID_PUBLISH_RECORD', 'Committed publication OTP key mode is not 0600.')
    live_key_raw = read_private_bytes(key_path)
    live_sha = hashlib.sha256(live_key_raw).hexdigest()
    if not isinstance(expected_otp_sha, str) or live_sha != expected_otp_sha:
        raise Refusal('INVALID_PUBLISH_RECORD', 'Committed publication OTP key does not match the journaled post-state.')
    from . import options_schema as schema
    try:
        canonical_key = schema._dl28_assert_otp_key(live_key_raw.decode('utf-8').strip())
    except (UnicodeDecodeError, schema.ConfigError) as exc:
        raise Refusal('INVALID_PUBLISH_RECORD', 'Committed publication OTP key is not canonical.') from exc
    if web_otp is None:
        raise Refusal('INVALID_PUBLISH_RECORD', 'Committed publication web env is missing the OTP key.')
    try:
        web_canonical = schema._dl28_assert_otp_key(web_otp)
    except schema.ConfigError as exc:
        raise Refusal('INVALID_PUBLISH_RECORD', 'Committed publication web env OTP key is not canonical.') from exc
    if web_canonical != canonical_key:
        raise Refusal(
            'INVALID_PUBLISH_RECORD',
            'Committed publication OTP key does not match the web env.',
        )
    if otp_rb is not None:
        owner = compose_gen._dl28_read_otp_owner(priv_dir)
        if (not isinstance(owner, dict) or owner.get('writer_id') != pub_id
                or owner.get('key_sha256') != otp_rb.get('post_sha256')):
            raise Refusal('INVALID_PUBLISH_RECORD', 'Committed publication OTP owner does not match the journaled post-state.')


def _parse_and_validate_publish_tx(root, live_compose_path):
    """Read-only parser and validator for PUBLISH_TX and its snapshot artifacts."""
    root = Path(root)
    pub_tx_path = root / PUBLISH_TX
    if not os.path.lexists(pub_tx_path):
        return None
    snap_path = root / PUBLISH_COMPOSE_SNAP
    try:
        record = json.loads(read_private(pub_tx_path))
    except ValueError as exc:
        raise Refusal('INVALID_PUBLISH_RECORD') from exc
    if not isinstance(record, dict) or record.get('version') != 1:
        raise Refusal('INVALID_PUBLISH_RECORD')
    kind = record.get('kind')
    if kind not in ('first-install', 'reinstall'):
        raise Refusal('INVALID_PUBLISH_RECORD')
    pub_id = record.get('publication_id')
    has_pub_id = 'publication_id' in record
    if has_pub_id and (not isinstance(pub_id, str) or not pub_id):
        raise Refusal('INVALID_PUBLISH_RECORD')
    phase = record.get('phase')
    if 'phase' in record and (not has_pub_id or phase not in ('committing', 'rolling_back')):
        raise Refusal('INVALID_PUBLISH_RECORD')
    if not has_pub_id and record.get('otp_rollback') is not None:
        raise Refusal('INVALID_PUBLISH_RECORD')
    rec_compose_path = record.get('compose_path')
    if (not isinstance(rec_compose_path, str) or not rec_compose_path
            or not os.path.isabs(rec_compose_path)
            or _canonical_file_path(rec_compose_path) != _canonical_file_path(live_compose_path)):
        raise Refusal('INVALID_PUBLISH_RECORD')
    _assert_safe_path(rec_compose_path)
    compose_present = record.get('compose_present')
    if not isinstance(compose_present, bool):
        raise Refusal('INVALID_PUBLISH_RECORD')
    owned_envs = None
    if 'owned_envs' in record:
        raw_owned = record.get('owned_envs')
        if (not isinstance(raw_owned, list)
                or not all(isinstance(fn, str) and fn in MANAGED_ENV_FILENAMES for fn in raw_owned)):
            raise Refusal('INVALID_PUBLISH_RECORD')
        owned_envs = set(raw_owned)
    _assert_safe_path(live_compose_path)
    gen_doc = _read_generation(root)
    is_clean_legacy_first_install = bool(
        not has_pub_id
        and kind == 'first-install'
        and compose_present is False
        and 'file_digests' in record
        and record.get('file_digests') == {}
        and record.get('compose_content') is None
        and record.get('compose_sha256') is None
        and record.get('compose_bytes', 0) == 0
    )

    def _legacy_first_install_committed():
        if not is_clean_legacy_first_install:
            return False
        if not isinstance(gen_doc, dict) or gen_doc.get('complete') is not True:
            return False
        if 'publication_id' in gen_doc:
            return False
        gen_files = gen_doc.get('files')
        if (not isinstance(gen_files, list) or not gen_files
                or not all(isinstance(fn, str) and fn in MANAGED_ENV_FILENAMES for fn in gen_files)):
            return False
        if owned_envs is not None and not (set(gen_files) <= owned_envs):
            return False
        if not os.path.lexists(live_compose_path):
            return False
        read_private_bytes(live_compose_path, max_size=8 * 1048576)
        for fn in gen_files:
            env_file = root / fn
            if not os.path.lexists(env_file):
                return False
            read_private_bytes(env_file)
        return True

    if has_pub_id:
        # Recognize a finished publication from phase and generation first.
        # A missing live Compose file is then a post-state failure, not an
        # incomplete transaction that rollback may undo. Explicit
        # rolling_back recovery stays on the unresolved path.
        completed_generation = bool(
            phase != 'rolling_back'
            and isinstance(gen_doc, dict)
            and gen_doc.get('complete') is True
            and gen_doc.get('publication_id') == pub_id
        )
        if completed_generation:
            _assert_committed_live_publication(root, live_compose_path, gen_doc, record, owned_envs)
            is_committed = True
        else:
            is_committed = False
    else:
        is_committed = _legacy_first_install_committed()

    def _validate_reinstall_manifest(keys_present):
        if kind != 'reinstall':
            return
        if GENERATION_FILE not in keys_present:
            raise Refusal('INVALID_PUBLISH_RECORD')
        if (root / GENERATION_FILE) not in saved_snap:
            if is_committed:
                return
            raise Refusal('INVALID_PUBLISH_RECORD')
        try:
            raw_prior_gen = saved_snap[root / GENERATION_FILE]
            prior_gen = json.loads(
                raw_prior_gen.decode('utf-8') if isinstance(raw_prior_gen, (bytes, bytearray)) else raw_prior_gen
            )
        except (ValueError, KeyError) as exc:
            raise Refusal('INVALID_PUBLISH_RECORD') from exc
        if (not isinstance(prior_gen, dict) or prior_gen.get('complete') is not True
                or not isinstance(prior_gen.get('files'), list) or not prior_gen['files']
                or not all(isinstance(fn, str) for fn in prior_gen['files'])):
            raise Refusal('INVALID_PUBLISH_RECORD')
        if not (set(prior_gen['files']) <= set(keys_present)):
            raise Refusal('INVALID_PUBLISH_RECORD')

    saved_snap = {}
    if 'file_digests' in record:
        digests = record.get('file_digests')
        if not isinstance(digests, dict):
            raise Refusal('INVALID_PUBLISH_RECORD')
        for fname, meta in digests.items():
            if (not isinstance(fname, str) or fname not in ALLOWED_PUBLISH_SNAP_FILENAMES
                    or not isinstance(meta, dict)):
                raise Refusal('INVALID_PUBLISH_RECORD')
            exp_fsha = meta.get('sha256')
            exp_fbytes = meta.get('bytes')
            if (not isinstance(exp_fsha, str) or not exp_fsha
                    or not isinstance(exp_fbytes, int) or isinstance(exp_fbytes, bool) or exp_fbytes < 0):
                raise Refusal('INVALID_PUBLISH_RECORD')
        if digests:
            snap_dir = root / PUBLISH_SNAP_DIR
            snap_dir_exists = os.path.lexists(snap_dir)
            if snap_dir_exists:
                private_root(snap_dir, create=False)
                if not snap_dir.is_dir():
                    raise Refusal('INVALID_PUBLISH_RECORD')
            elif not is_committed:
                raise Refusal('INVALID_PUBLISH_RECORD')
            if snap_dir_exists:
                for fname, meta in digests.items():
                    snap_file = snap_dir / fname
                    if not os.path.lexists(snap_file):
                        if is_committed:
                            continue
                        raise Refusal('INVALID_PUBLISH_RECORD')
                    f_raw = read_private_bytes(snap_file)
                    if len(f_raw) != meta['bytes'] or hashlib.sha256(f_raw).hexdigest() != meta['sha256']:
                        raise Refusal('INVALID_PUBLISH_RECORD')
                    saved_snap[root / fname] = f_raw
        _validate_reinstall_manifest(digests)
    else:
        files_map = record.get('files')
        if not isinstance(files_map, dict):
            raise Refusal('INVALID_PUBLISH_RECORD')
        for fname, content in files_map.items():
            if (not isinstance(fname, str) or fname not in ALLOWED_PUBLISH_SNAP_FILENAMES
                    or not isinstance(content, str)):
                raise Refusal('INVALID_PUBLISH_RECORD')
            saved_snap[root / fname] = content
        _validate_reinstall_manifest(files_map)
    if compose_present:
        exp_sha = record.get('compose_sha256')
        exp_bytes = record.get('compose_bytes')
        if (not isinstance(exp_sha, str) or not exp_sha
                or not isinstance(exp_bytes, int) or isinstance(exp_bytes, bool) or exp_bytes < 0):
            raise Refusal('INVALID_PUBLISH_RECORD')
        if os.path.lexists(snap_path):
            snap_raw = read_private_bytes(snap_path, max_size=8 * 1048576)
            if len(snap_raw) != exp_bytes or hashlib.sha256(snap_raw).hexdigest() != exp_sha:
                raise Refusal('INVALID_PUBLISH_RECORD')
            saved_snap[live_compose_path] = snap_raw
        elif not is_committed:
            raise Refusal('INVALID_PUBLISH_RECORD')
    elif record.get('compose_content') is not None:
        if not isinstance(record.get('compose_content'), str):
            raise Refusal('INVALID_PUBLISH_RECORD')
        saved_snap[live_compose_path] = record['compose_content']
    if 'otp_rollback' in record and record['otp_rollback'] is not None:
        _validate_otp_rollback_record(record['otp_rollback'], expected_pub_id=pub_id)
    if is_committed:
        return ('committed', record, None, owned_envs)
    if (not has_pub_id
            and isinstance(gen_doc, dict) and gen_doc.get('complete') is True
            and os.path.lexists(live_compose_path)):
        return ('ambiguous', record, saved_snap, owned_envs)
    return ('unresolved', record, saved_snap, owned_envs)


def _validate_publish_tx_read_only(root, live_compose_path=None):
    """Refuse malformed or unresolved PUBLISH_TX during read-only previews without mutating state."""
    root = Path(root)
    if not (root.exists() or root.is_symlink()):
        return
    compose_path = Path(live_compose_path) if live_compose_path is not None else (root / 'deploy-local.compose.yml')
    parsed = _parse_and_validate_publish_tx(root, compose_path)
    if parsed is not None:
        if parsed[0] == 'ambiguous':
            raise Refusal(
                'INVALID_PUBLISH_RECORD',
                'Ambiguous legacy v1 publication record lacks publication_id; refusing automatic reconciliation.',
            )
        if parsed[0] == 'unresolved':
            raise Refusal('UNMANAGED_VOLUME')


_INSTALL_LOCK_TLS = threading.local()
_PROCESS_INSTALL_LOCK_MU = threading.Lock()
_PROCESS_INSTALL_LOCKS = {}


def _held_install_locks():
    held = getattr(_INSTALL_LOCK_TLS, 'roots', None)
    if held is None:
        held = set()
        _INSTALL_LOCK_TLS.roots = held
    return held


def _install_lock_key(root):
    return os.path.realpath(os.path.abspath(os.fspath(root)))


def _is_install_lock_held_by_other_thread(root):
    key = _install_lock_key(root)
    tid = threading.get_ident()
    with _PROCESS_INSTALL_LOCK_MU:
        holders = _PROCESS_INSTALL_LOCKS.get(key)
        return bool(holders and any(h != tid for h in holders))


@contextlib.contextmanager
def _install_lock(root, *, create=False, non_blocking=False):
    root_path = Path(root)
    private_root(root_path, create=create)
    if not create and not (root_path.exists() or root_path.is_symlink()):
        yield False
        return
    key = _install_lock_key(root_path)
    held = _held_install_locks()
    if key in held:
        if non_blocking:
            raise BlockingIOError(errno.EAGAIN, 'install.lock already held by current thread')
        yield True
        return
    if not create and not os.access(root_path, os.W_OK):
        raise Refusal('OTP_COMMIT_RECOVERY_FAILED', 'Cannot acquire install lock in a read-only directory.')
    lock_path = root_path / 'install.lock'
    _assert_safe_path(lock_path)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as lock_handle:
        mode = fcntl.LOCK_EX | (fcntl.LOCK_NB if non_blocking else 0)
        fcntl.flock(lock_handle.fileno(), mode)
        held.add(key)
        tid = threading.get_ident()
        with _PROCESS_INSTALL_LOCK_MU:
            _PROCESS_INSTALL_LOCKS.setdefault(key, set()).add(tid)
        try:
            yield True
        finally:
            held.discard(key)
            with _PROCESS_INSTALL_LOCK_MU:
                holders = _PROCESS_INSTALL_LOCKS.get(key)
                if holders is not None:
                    holders.discard(tid)
                    if not holders:
                        _PROCESS_INSTALL_LOCKS.pop(key, None)


def _validate_unresolved_publish_generation(root, record, saved_snap):
    """Refuse stale or unrelated live generations before mutating files during rollback."""
    root = Path(root)
    kind = record.get('kind')
    intended_pub_id = record.get('publication_id')
    gen_state, gen_doc = _read_generation_strict(root)
    if gen_state == 'absent':
        gen_doc = None

    if kind == 'reinstall':
        raw_prior = saved_snap.get(root / GENERATION_FILE)
        if raw_prior is None:
            raise Refusal('INVALID_PUBLISH_RECORD')
        try:
            prior_gen = json.loads(
                raw_prior.decode('utf-8') if isinstance(raw_prior, (bytes, bytearray)) else raw_prior
            )
        except (ValueError, UnicodeDecodeError) as exc:
            raise Refusal('INVALID_PUBLISH_RECORD') from exc
        if not isinstance(prior_gen, dict) or prior_gen.get('complete') is not True:
            raise Refusal('INVALID_PUBLISH_RECORD')
        if gen_doc is None:
            raise Refusal(
                'OTP_GENERATION_MISMATCH',
                'Live generation is missing for interrupted reinstall; refusing stale rollback.',
            )
        prior_pub_id = prior_gen.get('publication_id')
        live_pub_id = gen_doc.get('publication_id')
        if gen_doc.get('complete') is True:
            matches_intended = bool(intended_pub_id and live_pub_id == intended_pub_id)
            matches_prior = (live_pub_id == prior_pub_id and gen_doc == prior_gen)
            if not (matches_intended or matches_prior):
                raise Refusal(
                    'OTP_GENERATION_MISMATCH',
                    'Live generation does not match interrupted publication; refusing stale rollback.',
                )
        else:
            allowed_ids = {pid for pid in (prior_pub_id, intended_pub_id) if isinstance(pid, str) and pid}
            if live_pub_id is not None and live_pub_id not in allowed_ids:
                raise Refusal(
                    'OTP_GENERATION_MISMATCH',
                    'Incomplete live generation belongs to another publication; refusing stale rollback.',
                )
    elif kind == 'first-install':
        if gen_doc is not None:
            live_pub_id = gen_doc.get('publication_id')
            if gen_doc.get('complete') is True:
                matches_intended = bool(intended_pub_id and live_pub_id == intended_pub_id)
                if not matches_intended:
                    raise Refusal(
                        'OTP_GENERATION_MISMATCH',
                        'Live generation does not match interrupted first-install; refusing stale rollback.',
                    )
            elif live_pub_id is not None and live_pub_id != intended_pub_id:
                raise Refusal(
                    'OTP_GENERATION_MISMATCH',
                    'Incomplete live generation belongs to another publication; refusing stale rollback.',
                )


def _reconcile_interrupted_publication(root, live_compose_path, *, otp_lock_held=False, install_lock_held=False):
    from . import compose_gen

    root = Path(root)
    if not (root.exists() or root.is_symlink()):
        return
    private_root(root, create=False)
    pub_tx_path = root / PUBLISH_TX
    snap_path = root / PUBLISH_COMPOSE_SNAP
    priv_dir = root / 'private'

    if install_lock_held or compose_gen._dl28_inherited_install_lock_held(root):
        inst_ctx = contextlib.nullcontext(True)
    elif otp_lock_held:
        # Never block on install.lock once .otp-key.lock is held (strict order: install.lock -> .otp-key.lock).
        inst_ctx = _install_lock(root, create=False, non_blocking=True)
    else:
        inst_ctx = _install_lock(root, create=False, non_blocking=False)

    try:
        with inst_ctx:
            if not otp_lock_held and (priv_dir.exists() or priv_dir.is_symlink()):
                otp_ctx = compose_gen._dl28_otp_lock(priv_dir, create=False)
            else:
                otp_ctx = contextlib.nullcontext()
            with otp_ctx:
                if os.path.lexists(root / GENERATION_FILE):
                    _read_generation_strict(root)
                parsed_pub = None
                if os.path.lexists(pub_tx_path):
                    status, _record, saved_snap, owned_envs = _parse_and_validate_publish_tx(root, live_compose_path)
                    if status == 'ambiguous':
                        raise Refusal(
                            'INVALID_PUBLISH_RECORD',
                            'Ambiguous legacy v1 publication record lacks publication_id; refusing automatic reconciliation.',
                        )
                    if status == 'unresolved':
                        _validate_unresolved_publish_generation(root, _record, saved_snap)
                        if isinstance(_record, dict) and _record.get('otp_rollback') is not None:
                            _inspect_external_otp_rollback(root, _record['otp_rollback'])
                    parsed_pub = (status, _record, saved_snap, owned_envs)
                if (priv_dir.exists() or priv_dir.is_symlink()) and os.path.lexists(
                    priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME
                ):
                    compose_gen._dl28_recover_pending_commit(priv_dir)
                if parsed_pub is not None:
                    status, _record, saved_snap, owned_envs = parsed_pub
                    _cleanup_restore_stage(root)
                    _cleanup_publish_live_stage(root)
                    _cleanup_external_stage(root)
                    if status == 'committed':
                        _cleanup_committed_publication(root)
                        return
                    if isinstance(_record, dict) and _record.get('phase') != 'rolling_back':
                        updated_record = dict(_record)
                        if not updated_record.get('publication_id'):
                            updated_record['publication_id'] = 'legacy-rollback-' + secrets.token_hex(16)
                        updated_record['phase'] = 'rolling_back'
                        _write_atomic_raw(pub_tx_path, json.dumps(updated_record, sort_keys=True))
                        sync_dir(root)
                    _restore_live_generation(root, live_compose_path, saved_snap, owned_envs=owned_envs)
                    if isinstance(_record, dict) and _record.get('otp_rollback') is not None:
                        _restore_external_otp_key(root, _record['otp_rollback'], lock_held=True)
                    pub_tx_path.unlink(missing_ok=True)
                    snap_path.unlink(missing_ok=True)
                    _remove_publish_snaps(root)
                    sync_dir(root)
                    return
                _cleanup_restore_stage(root)
                _cleanup_publish_live_stage(root)
                _cleanup_external_stage(root)
                gen_doc = _read_generation(root)
                if (
                    isinstance(gen_doc, dict)
                    and gen_doc.get('complete') is True
                    and os.path.lexists(live_compose_path)
                    and (os.path.lexists(snap_path) or os.path.lexists(root / PUBLISH_SNAP_DIR))
                ):
                    snap_path.unlink(missing_ok=True)
                    _remove_publish_snaps(root)
                    sync_dir(root)
    except BlockingIOError as exc:
        raise Refusal(
            'OTP_GENERATION_MISMATCH',
            'External publication is currently active.',
            'megaui.feishu.otp_hmac_key',
        ) from exc
    except compose_gen.ConfigError as exc:
        raise Refusal(exc.code, getattr(exc, 'message', None), getattr(exc, 'key', None)) from exc


def _matches_live_retained_pg_target(
    root,
    project,
    values,
    cand_raw,
    *,
    active_pg_storage,
    active_pg_addr,
    active_pg_pub,
):
    if active_pg_storage is None or not isinstance(cand_raw, dict):
        return False
    cand_model = copy.deepcopy(cand_raw)
    configure_binds(cand_model, values)
    pgdata_hint = active_pg_storage.get('pgdata') if isinstance(active_pg_storage, dict) else None
    if _classify_pgdata_mount(cand_model, values, project=project, pgdata_hint=pgdata_hint) != 'retained_bind':
        return False
    if not _pg_storage_matches(
        _intended_pg_storage(root, values, model=cand_model, project=project, pgdata_hint=pgdata_hint),
        active_pg_storage,
    ):
        return False
    cand_addr = _model_pg_address(cand_model) or 'postgres:5432'
    if cand_addr != active_pg_addr:
        return False
    cand_pub = _model_host_pg_published_addresses(cand_model)
    if (active_pg_pub is not None or cand_pub is not None) and cand_pub != active_pg_pub:
        return False
    expected_exact, has_external = _model_volume_identities(project, cand_model)
    if has_external or inspect_volumes(project, exact_names=expected_exact):
        return False
    stripped = copy.deepcopy(cand_model)
    pg_svc = (stripped.get('services') or {}).get('postgres')
    if not isinstance(pg_svc, dict):
        return False
    pg_vols = list(pg_svc.get('volumes') or [])
    _pgdata_env, _pgdata_exp, _pgdata_known, best_mounts = _resolve_pgdata_mounts(
        pg_svc, project=None, pgdata_hint=pgdata_hint
    )
    if len(best_mounts) != 1:
        return False
    match_target = best_mounts[0][2]
    filtered_vols = []
    removed = False
    for mount in pg_vols:
        if not removed:
            if isinstance(mount, dict) and str(mount.get('target') or '').rstrip('/') == match_target.rstrip('/'):
                removed = True
                continue
            if isinstance(mount, str) and ':' in mount and mount.split(':', 2)[1].rstrip('/') == match_target.rstrip('/'):
                removed = True
                continue
        filtered_vols.append(mount)
    pg_svc['volumes'] = filtered_vols
    return not retained_mounts(stripped, values)


def regenerate_from_state(state, *, dry_run=False, environ=None, saved_path=None):
    env_map = os.environ if environ is None else environ
    resolve_legacy_default_project(state, environ=env_map, require_docker_inventory=not dry_run)
    values = state['values']
    project = values['deployment.project_name']
    root = require_derived_secrets_dir(values)
    if not dry_run and not values['deployment.non_interactive']:
        raise Refusal('NON_INTERACTIVE_REQUIRED')
    provenance = state.get('provenance') or {}
    is_regen = bool(state.get('regenerate_secrets') or values.get('deployment.regenerate_secrets'))
    is_resume_only = bool(values.get('deployment.resume_secrets_rotation'))
    explicit_compose = provenance.get('compose.file', 'default') != 'default'
    explicit_pg_override = provenance.get('paths.postgres_dir') not in (None, 'default', 'saved')
    pre_wal_tx = state.get('_pre_wal_tx') if not dry_run else None
    if not dry_run and pre_wal_tx is None:
        pre_wal_tx = _observe_pending_wal_tx(root)

    def _load_prior_values():
        from . import config_loader, options_schema as schema

        state_file = (
            Path(saved_path)
            if saved_path is not None
            else Path(schema.coerce_value('deployment.deploy_dir', values['deployment.deploy_dir'], environ=env_map))
            / config_loader.DEFAULT_STATE_FILENAME
        )
        prior_vals = {}
        saved_map = {}
        if config_loader.saved_state_exists(state_file, environ=env_map):
            try:
                prior_state = schema._blank_state()
                saved_map = schema.read_saved_values(state_file, environ=env_map)
                config_loader.apply_mapping(prior_state, saved_map, 'saved', environ=env_map)
                schema.derive_values(prior_state, environ=env_map, validate_ports=False, require_external_secrets=False)
                if prior_state['values'].get('deployment.project_name') == project:
                    prior_vals = dict(prior_state['values'])
                    if 'deployment.platform' not in saved_map:
                        prior_vals['deployment.platform'] = values['deployment.platform']
            except schema.ConfigError as exc:
                raise Refusal(exc.code) from exc
        return prior_vals, saved_map

    def _precheck_retained_binds(prior_vals):
        has_ext_supply = any(values.get(k) for k in EXTERNAL_BIZ_KEYS) or bool(values.get('database.external_admin_url'))
        missing_pg_with_dsn = not (root / 'postgres.env').exists() and _has_saved_business_dsn(root)
        if not is_regen or is_resume_only or _has_pending_wal(root) or has_ext_supply or missing_pg_with_dsn:
            return
        has_pg_candidate = (
            retained(values.get('paths.postgres_dir'))
            or retained(prior_vals.get('paths.postgres_dir'))
            or os.path.lexists(root / 'deploy-local.compose.yml')
            or (bool(values.get('compose.file')) and (root / 'postgres.env').exists())
        )
        if not has_pg_candidate:
            for pkey in EXTERNAL_ACTIVE_BIND_KEYS:
                if retained(values.get(pkey)) or retained(prior_vals.get(pkey)):
                    raise Refusal('ROTATION_REQUIRED')
        has_saved_env = root.exists() and (os.path.lexists(root / 'postgres.env') or any(root.glob('*.env')))
        if not has_saved_env and (retained(values.get('paths.postgres_dir')) or retained(prior_vals.get('paths.postgres_dir'))):
            raise Refusal('ROTATION_REQUIRED')

    def _run():
        if root.exists():
            _validate_live_files(root)
            if dry_run:
                _validate_publish_tx_read_only(root)
        if not dry_run and pre_wal_tx is not None:
            if not _has_pending_wal(root):
                if _completed_generation_for_target(root, values):
                    return
                raise Refusal('ROTATION_TARGET_CHANGED')
            cur_wal_tx = _observe_pending_wal_tx(root)
            if (
                pre_wal_tx != '__OBSERVED_UNREADABLE__'
                and cur_wal_tx is not None
                and cur_wal_tx != '__OBSERVED_UNREADABLE__'
                and cur_wal_tx != pre_wal_tx
            ):
                raise Refusal('ROTATION_TARGET_CHANGED')
        if root.exists() and not dry_run and (is_regen or _has_pending_wal(root)):
            _assert_no_interrupted_install_for_rotation(root)
            _cleanup_restore_stage(root)
            _cleanup_publish_live_stage(root)
            _cleanup_external_stage(root)
        prior_values, prior_saved_map = _load_prior_values()
        _precheck_retained_binds(prior_values)
        has_ext_supply = any(values.get(k) for k in EXTERNAL_BIZ_KEYS) or bool(values.get('database.external_admin_url'))
        missing_pg_with_dsn = not (root / 'postgres.env').exists() and _has_saved_business_dsn(root)
        is_ext_regen = is_regen and (has_ext_supply or missing_pg_with_dsn)
        if _has_pending_wal(root):
            wal_record = json.loads(read_private(root / WAL))
            if not isinstance(wal_record, dict):
                raise Refusal('INVALID_ROTATION_RECORD')
            if wal_record.get('external'):
                return regenerate_project(root, values, dry_run=dry_run)
            if has_ext_supply or values.get('database.mode') == 'external':
                raise Refusal('ROTATION_TARGET_CHANGED')
            wal_ep = wal_record.get('local_endpoint') if isinstance(wal_record.get('local_endpoint'), str) else None
            model, saved_model, expected_addr, _raw_model, _source = _resolve_cli_local_endpoint(
                root, project, values, provenance, load_default_model=False, fallback_addr=wal_ep,
                on_resume=True,
            )
            caller_compose_ovr = provenance.get('compose.file', 'default') not in ('default', 'saved')
            return regenerate_project(
                root,
                values,
                model=model,
                saved_model=saved_model,
                address=expected_addr or 'postgres:5432',
                dry_run=dry_run,
                expected_address=expected_addr,
                explicit_compose=caller_compose_ovr,
                explicit_pg_override=explicit_pg_override,
            )
        if not is_regen or is_resume_only:
            if not _completed_generation_for_target(root, values):
                if is_resume_only:
                    raise Refusal('ROTATION_TARGET_CHANGED' if pre_wal_tx is not None else 'ROTATION_TARGET_MISSING')
                raise Refusal('UNKNOWN_ARGUMENT')
            return
        if is_ext_regen or values.get('database.mode') == 'external':
            return regenerate_project(root, values, dry_run=dry_run)
        if dry_run:
            if prior_values:
                for pkey in ('paths.postgres_dir', 'paths.rustfs_dir', 'paths.redis_dir', 'paths.mega2_data_dir'):
                    pval = prior_values.get(pkey)
                    if pval and retained(pval):
                        cval = values.get(pkey)
                        if not cval or os.path.realpath(Path(pval).expanduser()) != os.path.realpath(Path(cval).expanduser()):
                            raise Refusal('ROTATION_REQUIRED')
            has_pg_candidate = (
                retained(values.get('paths.postgres_dir'))
                or retained(prior_values.get('paths.postgres_dir'))
                or os.path.lexists(root / 'deploy-local.compose.yml')
                or (bool(values.get('compose.file')) and (root / 'postgres.env').exists())
            )
            if not has_pg_candidate and any(
                retained(values.get(pkey)) for pkey in ('paths.rustfs_dir', 'paths.redis_dir', 'paths.mega2_data_dir')
            ):
                raise Refusal('ROTATION_REQUIRED')
            if retained(values.get('paths.postgres_dir')):
                if not (root / 'postgres.env').exists():
                    raise Refusal('ROTATION_TARGET_MISSING')
                targets = rotation_targets(root, 'mega2', None, mode=values.get('deployment.mode'))
                if not _has_pending_wal(root) and len(set(targets.values())) != 1:
                    raise Refusal('CREDENTIAL_CONFLICT')
                _validate_rotated_payload_sizes(root, targets, '0' * 64)
                _assert_no_inline_rotation_consumers(root, 'mega2', None, targets)
                if not _has_pending_wal(root):
                    _preflight_fresh_generation_marker(root, targets)
            has_explicit_tpl = bool(values.get('compose.file')) or os.path.lexists(root / 'deploy-local.compose.yml')
            if not has_explicit_tpl:
                platform = 'linux' if values['deployment.platform'] == 'linux' else 'macos-orbstack'
                default_name = platform + '-' + values['deployment.mode'] + '-compose.yml'
                in_deploy = Path(values['deployment.deploy_dir']).expanduser().absolute() / default_name
                if retained(values.get('paths.postgres_dir')):
                    if not prior_values:
                        req_mode = values.get('deployment.mode', 'storage-only')
                        has_megaui_envs = root.exists() and any(
                            os.path.lexists(root / fn)
                            for fn in ('megaui-next.env', 'website-next.env', 'megaui-collab.env', 'website-db-init.env')
                        )
                        has_core_envs = root.exists() and (
                            any(os.path.lexists(root / f'{svc}.env') for svc in CORE_SERVICES)
                            or any(os.path.lexists(root / fn) for fn in ('rustfs-secret', 'rustfs-access', 'postgres-password'))
                        )
                        has_megaui_prior = root.exists() and (has_megaui_envs or _has_legacy_megaui_evidence(root))
                        prior_mode = 'megaui' if has_megaui_prior else ('storage-only' if has_core_envs else req_mode)
                        candidate_modes = {req_mode}
                        if has_megaui_prior:
                            candidate_modes.add('megaui')
                        elif has_core_envs:
                            candidate_modes.add('storage-only')
                        dep_dir_val = values.get('deployment.deploy_dir')
                        has_prior_mode_tpl = False
                        has_dep_tpl = False
                        if dep_dir_val:
                            dep_dir_path = Path(dep_dir_val).expanduser().absolute()
                            has_prior_mode_tpl = any(
                                (dep_dir_path / f'{plat}-{prior_mode}-compose.yml').is_file()
                                for plat in ('linux', 'macos-orbstack')
                            )
                            has_dep_tpl = any(
                                (dep_dir_path / f'{plat}-{pm}-compose.yml').is_file()
                                for pm in candidate_modes
                                for plat in ('linux', 'macos-orbstack')
                            )
                        if prior_mode != req_mode and not has_prior_mode_tpl:
                            raise Refusal('ROTATION_REQUIRED')
                        if has_dep_tpl:
                            pass
                        else:
                            return
                    else:
                        return
                if not in_deploy.is_file():
                    has_prior_tpl = bool(
                        prior_values
                        and (prior_values.get('compose.file') or _resolve_deployed_compose_source(prior_values))
                    )
                    if not has_prior_tpl:
                        req_mode = values.get('deployment.mode', 'storage-only')
                        has_megaui_envs = root.exists() and any(
                            os.path.lexists(root / fn)
                            for fn in ('megaui-next.env', 'website-next.env', 'megaui-collab.env', 'website-db-init.env')
                        )
                        has_core_envs = root.exists() and (
                            any(os.path.lexists(root / f'{svc}.env') for svc in CORE_SERVICES)
                            or any(os.path.lexists(root / fn) for fn in ('rustfs-secret', 'rustfs-access', 'postgres-password'))
                        )
                        has_megaui_prior = root.exists() and (has_megaui_envs or _has_legacy_megaui_evidence(root))
                        prior_mode = 'megaui' if has_megaui_prior else ('storage-only' if has_core_envs else req_mode)
                        candidate_modes = {req_mode}
                        if has_megaui_prior:
                            candidate_modes.add('megaui')
                        elif has_core_envs:
                            candidate_modes.add('storage-only')
                        dep_dir_val = values.get('deployment.deploy_dir')
                        has_dep_tpl = False
                        if dep_dir_val:
                            dep_dir_path = Path(dep_dir_val).expanduser().absolute()
                            has_dep_tpl = any(
                                (dep_dir_path / f'{plat}-{pm}-compose.yml').is_file()
                                for pm in candidate_modes
                                for plat in ('linux', 'macos-orbstack')
                            )
                        if prior_mode == req_mode and not has_dep_tpl:
                            try:
                                has_containers = bool(
                                    quiet(['docker', 'ps', '-aq', '--filter', 'label=com.docker.compose.project=' + project]).strip()
                                )
                            except Refusal as exc:
                                if exc.code != 'PROBE_FAILED':
                                    raise
                                has_containers = False
                            if has_containers:
                                raise Refusal('ROTATION_REQUIRED')
                            try:
                                has_vols = inspect_volumes(project)
                            except Refusal as exc:
                                if exc.code != 'PROBE_FAILED':
                                    raise
                                has_vols = False
                            if has_vols:
                                raise Refusal('ROTATION_REQUIRED')
                            return
        raw_model = None
        source = None
        if values.get('database.mode') != 'external' and not values.get('database.external_mega2_url'):
            model, saved_model, address, raw_model, source = _resolve_cli_local_endpoint(
                root, project, values, provenance, load_default_model=True, fallback_addr='postgres:5432'
            )
        else:
            source = _resolve_compose_source(values)
            raw_model = json.loads(quiet(['docker', 'compose', '-p', project, '-f', source, 'config', '--format', 'json']))
            model = copy.deepcopy(raw_model)
            configure_binds(model, values)
            saved_model = None
            address = 'postgres:5432'
        prior_model = None
        if prior_values:
            eff_prior_values = dict(prior_values)
            prev_compose_disk = root / 'deploy-local.compose.yml'
            gen_disk = _read_generation(root) if root.exists() else None
            disk_mode = (
                gen_disk.get('mode')
                if isinstance(gen_disk, dict) and gen_disk.get('complete') is True and gen_disk.get('mode') in ('megaui', 'storage-only')
                else None
            )
            if disk_mode is None and os.path.lexists(prev_compose_disk) and not prev_compose_disk.is_symlink():
                try:
                    prev_disk_txt = read_regular_text(prev_compose_disk)
                    if prev_disk_txt.lstrip().startswith('{'):
                        prev_disk_svcs = set((_parse_json_compose(prev_disk_txt).get('services') or {}).keys())
                        if prev_disk_svcs & {'megaui-next', 'website-next', 'megaui-collab', 'website-db-init'}:
                            disk_mode = 'megaui'
                        elif prev_disk_svcs:
                            disk_mode = 'storage-only'
                except Refusal:
                    pass
            if disk_mode and disk_mode != eff_prior_values.get('deployment.mode') and not eff_prior_values.get('compose.file'):
                eff_prior_values['deployment.mode'] = disk_mode
            deployed_source = _resolve_deployed_compose_source(eff_prior_values)
            prior_source = eff_prior_values.get('compose.file') or deployed_source or _resolve_compose_source(eff_prior_values)
            if raw_model is not None and source is not None and os.path.abspath(prior_source) == os.path.abspath(source):
                prior_model = copy.deepcopy(raw_model)
            else:
                prior_model = json.loads(quiet(['docker', 'compose', '-p', project, '-f', prior_source, 'config', '--format', 'json']))
            configure_binds(prior_model, eff_prior_values)
            if 'ports.postgres' in prior_saved_map and eff_prior_values.get('ports.postgres') and _extract_postgres_published_ports(prior_model):
                _set_postgres_published_port(prior_model, int(eff_prior_values['ports.postgres']))
        else:
            req_mode = values.get('deployment.mode', 'storage-only')
            has_megaui_envs = root.exists() and any(
                os.path.lexists(root / fn)
                for fn in ('megaui-next.env', 'website-next.env', 'megaui-collab.env', 'website-db-init.env')
            )
            has_core_envs = root.exists() and (
                any(os.path.lexists(root / f'{svc}.env') for svc in CORE_SERVICES)
                or any(os.path.lexists(root / fn) for fn in ('rustfs-secret', 'rustfs-access', 'postgres-password'))
            )
            has_megaui_prior = root.exists() and (has_megaui_envs or _has_legacy_megaui_evidence(root))
            if has_megaui_prior:
                prior_mode = 'megaui'
            elif has_core_envs:
                prior_mode = 'storage-only'
            else:
                prior_mode = req_mode
            candidate_modes = {req_mode}
            if has_megaui_prior:
                candidate_modes.add('megaui')
            elif has_core_envs:
                candidate_modes.add('storage-only')
            dep_dir_val = values.get('deployment.deploy_dir')
            dep_templates = []
            if dep_dir_val:
                dep_dir_path = Path(dep_dir_val).expanduser().absolute()
                for pm in sorted(candidate_modes):
                    for plat in ('linux', 'macos-orbstack'):
                        cand = dep_dir_path / f'{plat}-{pm}-compose.yml'
                        if cand.is_file():
                            dep_templates.append((pm, cand))
            checked_prior_mode_tpl = any(pm == prior_mode for pm, _c in dep_templates)
            rendered_dep_tpls = {}
            is_live_pg_target = retained_pg_bind(
                root,
                values,
                model=model,
                saved_model=saved_model,
                allow_path_fallback=(provenance.get('paths.postgres_dir') != 'saved'),
            )
            active_pg_storage = _intended_pg_storage(root, values, model=model, saved_model=saved_model) if is_live_pg_target else None
            active_pg_addr = address or (_model_pg_address(model) if model is not None else None) or 'postgres:5432'
            active_pg_pub = _model_host_pg_published_addresses(model) if model is not None else None
            for _pm, tpl in dep_templates:
                if source is not None and os.path.abspath(str(tpl)) == os.path.abspath(source):
                    continue
                cand_raw = json.loads(quiet(['docker', 'compose', '-p', project, '-f', str(tpl), 'config', '--format', 'json']))
                rendered_dep_tpls[os.path.abspath(str(tpl))] = cand_raw
                if inspect_model_storage(project, cand_raw, values):
                    if not (
                        is_live_pg_target
                        and _matches_live_retained_pg_target(
                            root,
                            project,
                            values,
                            cand_raw,
                            active_pg_storage=active_pg_storage,
                            active_pg_addr=active_pg_addr,
                            active_pg_pub=active_pg_pub,
                        )
                    ):
                        raise Refusal('ROTATION_REQUIRED')
            if (
                prior_mode != req_mode
                and not os.path.lexists(root / 'deploy-local.compose.yml')
                and not checked_prior_mode_tpl
            ):
                raise Refusal('ROTATION_REQUIRED')
            if prior_mode == req_mode:
                prior_model = raw_model
            else:
                prior_src_guess = _resolve_compose_source({
                    'deployment.platform': values.get('deployment.platform'),
                    'deployment.mode': prior_mode,
                    'deployment.deploy_dir': values.get('deployment.deploy_dir') or '',
                })
                prior_src_abs = os.path.abspath(prior_src_guess)
                if prior_src_abs in rendered_dep_tpls:
                    prior_model = rendered_dep_tpls[prior_src_abs]
                elif Path(prior_src_guess).is_file():
                    prior_model = json.loads(quiet(['docker', 'compose', '-p', project, '-f', prior_src_guess, 'config', '--format', 'json']))
                else:
                    prior_model = None
        value_states = state.get('value_states') or {}
        explicit_options = {
            k for k in set(value_states) | set(provenance)
            if value_states.get(k) == 'explicit' or provenance.get(k) not in (None, 'default', 'saved')
        }
        explicit_pg_port = int(values['ports.postgres']) if 'ports.postgres' in explicit_options else None
        effective_pg_port = explicit_pg_port
        if explicit_pg_port is not None and model is not None and _extract_postgres_published_ports(model):
            _set_postgres_published_port(model, explicit_pg_port)
        elif (
            explicit_pg_port is None
            and not explicit_compose
            and saved_model is not None
            and model is not None
            and _extract_postgres_published_ports(model)
        ):
            saved_pg_ports = _extract_postgres_published_ports(saved_model)
            if len(saved_pg_ports) == 1 and address and address.startswith(('127.0.0.1:', 'localhost:')):
                effective_pg_port = saved_pg_ports[0][1]
                _set_postgres_published_port(model, effective_pg_port)
        return regenerate_project(
            root,
            values,
            model=model,
            saved_model=saved_model,
            address=address,
            dry_run=dry_run,
            allow_pg_path_fallback=(provenance.get('paths.postgres_dir') != 'saved'),
            prior_values=prior_values,
            prior_model=prior_model,
            explicit_compose=explicit_compose,
            explicit_pg_override=explicit_pg_override,
            explicit_options=explicit_options,
            explicit_pg_port=effective_pg_port,
        )

    private_root(root, create=False)
    _precheck_retained_binds(_load_prior_values()[0])
    if dry_run:
        return _run()
    with _install_lock(root, create=True, non_blocking=True):
        return _run()


def _is_explicit_override(state, key):
    value_states = state.get('value_states') or {}
    provenance = state.get('provenance') or {}
    return (
        value_states.get(key) in ('explicit', 'explicit-empty')
        or provenance.get(key) not in (None, 'default')
    )


def _apply_external_compose_overrides(state, model, *, explicit_otp_key=None, plan=None, dry_run=False):
    from . import compose_gen, options_schema as schema

    values = state['values']
    if values.get('access.scope') == 'external':
        raise Refusal(
            'UNSUPPORTED_EXTERNAL_OVERRIDE',
            'access.scope=external is not supported with database.mode=external non-interactive install.',
        )
    if any(_is_explicit_override(state, k) for k in values if k.startswith('images.')):
        compose_gen.apply_images(model, state)
    if values.get('deployment.mode') == 'megaui':
        services = model.get('services') or {}
        web_spec = services.get('megaui-next')
        if isinstance(web_spec, dict):
            provenance = state.get('provenance') or {}
            feishu_enabled = bool(values.get('megaui.feishu.enabled'))
            try:
                schema.dl28_validate_feishu_credentials(state)
                deploy_dir = values.get('deployment.deploy_dir')
                project_name = values.get('deployment.project_name')
                key_path = None
                effective_explicit_otp = explicit_otp_key
                if feishu_enabled and deploy_dir and project_name:
                    authority = os.path.join(str(deploy_dir), 'secrets', str(project_name))
                    key_path = compose_gen.dl28_otp_key_path(authority)
                    authority_path = Path(authority)
                    priv_dir = authority_path / 'private'
                    if dry_run:
                        _validate_publish_tx_read_only(authority_path)
                        compose_gen._dl28_check_pending_commit_read_only(priv_dir)
                    if effective_explicit_otp in (None, ''):
                        if not os.path.lexists(key_path):
                            managed_otp = None
                            if not dry_run and (priv_dir.exists() or priv_dir.is_symlink()):
                                with compose_gen._dl28_publication_lock(priv_dir, create_otp=False) as inst_held:
                                    compose_gen._dl28_resolve_outstanding_publication(
                                        priv_dir, install_lock_held=inst_held
                                    )
                                    compose_gen._dl28_recover_pending_commit(priv_dir)
                                    if not os.path.lexists(key_path):
                                        managed_otp = _recover_managed_external_otp_key(authority_path, plan=plan)
                            else:
                                managed_otp = _recover_managed_external_otp_key(authority_path, plan=plan)
                            if managed_otp is not None:
                                effective_explicit_otp = compose_gen._dl28_select_otp_key(
                                    existing_key=managed_otp,
                                    provided=values.get('megaui.feishu.otp_hmac_key'),
                                    key_provenance=provenance.get(schema.FEISHU_OTP_KEY),
                                )
                web_env = compose_gen.dl28_megaui_env(
                    state,
                    key_path=key_path,
                    explicit_otp_key=effective_explicit_otp,
                    read_only=dry_run,
                )
            except schema.ConfigError as exc:
                raise Refusal(exc.code, getattr(exc, 'message', None), getattr(exc, 'key', None)) from exc
            if web_env or not feishu_enabled:
                if isinstance(web_spec.get('environment'), list):
                    web_spec['environment'] = compose_gen._env_as_dict(web_spec.get('environment'))
                if web_env or isinstance(web_spec.get('environment'), dict):
                    svc_env = web_spec.setdefault('environment', {})
                    if isinstance(svc_env, dict):
                        if web_env:
                            svc_env.update({k: str(v).replace('$', '$$') for k, v in web_env.items()})
                        if not feishu_enabled:
                            _strip_feishu_env_keys(svc_env, values=values, provenance=provenance)
    port_override_keys = [
        k for k in values
        if k.startswith('ports.') or k in ('access.bind_ip', 'ssh.enabled', 'ssh.port', 'ssh.receive_pack')
    ]
    if any(_is_explicit_override(state, k) for k in port_override_keys):
        schema.validate_port_bindings(state)
        excluded = _excluded_external_services(values)
        selected_model = model
        if isinstance(model, dict) and isinstance(model.get('services'), dict) and excluded:
            selected_model = copy.deepcopy(model)
            selected_model['services'] = {
                k: v for k, v in selected_model['services'].items() if k not in excluded
            }
        base_ports = compose_gen.collect_external_base_ports(selected_model)
        ports_model = compose_gen.ports_override_model(state, config=selected_model, include_gateway=False)
        for svc_name, body in (ports_model.get('services') or {}).items():
            svc_spec = (model.get('services') or {}).get(svc_name)
            if not isinstance(svc_spec, dict):
                continue
            if body.get('ports_override') is not None:
                svc_spec['ports'] = copy.deepcopy(body['ports_override'])
            if isinstance(body.get('environment'), dict):
                if isinstance(svc_spec.get('environment'), list):
                    svc_spec['environment'] = compose_gen._env_as_dict(svc_spec.get('environment'))
                svc_env = svc_spec.setdefault('environment', {})
                if isinstance(svc_env, dict):
                    svc_env.update(copy.deepcopy(body['environment']))
            if 'command' in body:
                svc_spec['command'] = copy.deepcopy(body['command'])
            if 'healthcheck_test' in body:
                hc = svc_spec.get('healthcheck')
                hc = copy.deepcopy(hc) if isinstance(hc, dict) else {}
                hc['test'] = copy.deepcopy(body['healthcheck_test'])
                svc_spec['healthcheck'] = hc
        compose_gen.apply_external_port_env_updates(state, model, base_ports)


def _excluded_external_container_ids(project, excluded_services):
    excluded_targets = sorted(set(excluded_services) - {'postgres'})
    if not excluded_targets:
        return []
    ids = []
    seen = set()
    for svc in excluded_targets:
        out = quiet([
            'docker', 'ps', '-aq',
            '--filter', f'label=com.docker.compose.project={project}',
            '--filter', f'label=com.docker.compose.service={svc}',
        ])
        for line in out.splitlines():
            cid = line.strip()
            if not cid:
                continue
            if not re.fullmatch(r'[A-Za-z0-9_.-]+', cid):
                raise Refusal('PROBE_FAILED')
            if cid not in seen:
                seen.add(cid)
                ids.append(cid)
    return ids


def _persist_external_topology_state(state, *, saved_path=None, state_saver=None, environ=None, unset_keys=None):
    """Persist non-secret external PostgreSQL topology metadata to deploy-state.json."""
    from . import config_loader, options_schema as schema

    env_map = os.environ if environ is None else environ
    values = state['values']
    project = values['deployment.project_name']
    target_path = (
        Path(saved_path)
        if saved_path is not None
        else Path(schema.coerce_value('deployment.deploy_dir', values['deployment.deploy_dir'], environ=env_map))
        / config_loader.DEFAULT_STATE_FILENAME
    )
    with schema.locked_saved_state(target_path, environ=env_map):
        saved_vals = (
            schema.read_saved_values(target_path, environ=env_map)
            if config_loader.saved_state_exists(target_path, environ=env_map)
            else {}
        )
        if saved_vals.get('deployment.project_name') not in (None, project):
            return
        for ukey in (unset_keys or ()):
            canonical = schema.DEPRECATED_KEY_ALIASES.get(ukey, ukey)
            if canonical not in schema.OPTIONS:
                raise schema.ConfigError('UNKNOWN_OPTION', 'The option is not declared.', ukey)
            saved_vals.pop(canonical, None)
        saved_vals['database.mode'] = 'external'
        saved_vals['deployment.project_name'] = project
        saved_vals['deployment.mode'] = values['deployment.mode']
        if values.get('database.external_prebuilt') or (state.get('value_states') or {}).get('database.external_prebuilt') in ('explicit', 'explicit-empty'):
            saved_vals['database.external_prebuilt'] = bool(values['database.external_prebuilt'])
        if values.get('database.sslmode'):
            saved_vals['database.sslmode'] = values['database.sslmode']
        persist_state = schema._blank_state()
        config_loader.apply_mapping(persist_state, saved_vals, 'saved', environ=env_map)
        save_fn = schema.save_state if state_saver is None else state_saver
        save_fn(persist_state, target_path, environ=env_map)


def install_external_from_state(state, *, saved_path=None, state_saver=None, environ=None, unset_keys=None):
    values = state['values']
    if values.get('database.mode') != 'external':
        raise Refusal('UNKNOWN_ARGUMENT')
    if not values.get('deployment.non_interactive'):
        raise Refusal('NON_INTERACTIVE_REQUIRED')
    _validate_external_mode_scope(values)
    root = require_derived_secrets_dir(values)
    private_root(root)
    if root.exists() and ((root / 'postgres.env').exists() or _has_pending_wal(root)):
        raise Refusal('EXTERNAL_PG_STATE_CONFLICT')
    needs_mig_pre = _compose_has_mega2_migrator(values)
    external_plan(values, values['deployment.mode'], needs_mega2_migration=needs_mig_pre)
    project = values['deployment.project_name']
    verified = _verify_external_with_migrator(values, needs_mega2_migration=needs_mig_pre)
    with _install_lock(root, create=True, non_blocking=True):
        live_compose_path = root / 'deploy-local.compose.yml'
        _reconcile_interrupted_publication(root, live_compose_path, install_lock_held=True)
        mode_prov = (state.get('provenance') or {}).get('deployment.mode')
        if values.get('deployment.mode') == 'storage-only' and mode_prov not in ('cli', 'env', 'config', 'tui'):
            prior_saved = saved_values(root, validate_dsns=False)
            prior_gen_check = _read_generation(root)
            has_gen_megaui = isinstance(prior_gen_check, dict) and any(
                fn in MEGAUI_ONLY_ENV_FILES for fn in (prior_gen_check.get('files') or ())
            )
            if _is_recorded_megaui_deployment(root, prior_saved) or has_gen_megaui:
                raise Refusal(
                    'STACK_MODE_MISMATCH',
                    'Explicit deployment.mode=storage-only is required to retire an existing MegaUI installation.',
                    'deployment.mode',
                )
        source = _resolve_compose_source(values)
        model = json.loads(quiet(['docker', 'compose', '-p', project, '-f', source, 'config', '--format', 'json']))
        configure_binds(model, values)
        address = 'postgres:5432'
        from . import compose_gen, options_schema as schema
        try:
            compose_gen.validate_mode_services(
                model,
                values['deployment.mode'],
                external=True,
                prebuilt=bool(values.get('database.external_prebuilt', False)),
            )
        except schema.ConfigError as exc:
            raise Refusal(exc.code, getattr(exc, 'message', None), getattr(exc, 'key', None)) from exc
        needs_mega2_migration = _service_is_active(model, 'mega2-migrator')
        if needs_mega2_migration and not verified.get('migrator_probed'):
            mig_plan = external_plan(values, values['deployment.mode'], needs_mega2_migration=True)
            _probe_mega2_migrator(mig_plan)
            verified['urls'].update(mig_plan['urls'])
            verified['migrator_probed'] = True
        priv_dir = root / 'private'
        otp_key_path = priv_dir / 'ENTERPRISE_OTP_HMAC_KEY'
        needs_otp = bool(values.get('deployment.mode') == 'megaui' and values.get('megaui.feishu.enabled'))
        effective_otp_key = None
        existing_otp_key = None
        live_otp_key = None
        pre_otp_sha = ''
        prior_otp_bytes = None
        prior_otp_sha = None
        prior_otp_owner = None
        need_otp_write = False
        if needs_otp:
            try:
                schema.dl28_validate_feishu_credentials(state)
                managed_otp_key = None
                if priv_dir.exists() or priv_dir.is_symlink():
                    with compose_gen._dl28_otp_lock(priv_dir, create=False):
                        compose_gen._dl28_recover_pending_commit(priv_dir)
                        if otp_key_path.exists() or otp_key_path.is_symlink():
                            live_otp_key = compose_gen._dl28_read_existing_otp_key(otp_key_path)
                            pre_otp_sha = compose_gen._dl28_file_sha256(otp_key_path) or ''
                            _, otp_h = compose_gen._dl28_open_regular(otp_key_path, binary=True)
                            with otp_h:
                                prior_otp_bytes = otp_h.read()
                            prior_otp_sha = hashlib.sha256(prior_otp_bytes).hexdigest()
                            prior_otp_owner = compose_gen._dl28_read_otp_owner(priv_dir)
                        else:
                            managed_otp_key = _recover_managed_external_otp_key(root, plan=verified)
                else:
                    managed_otp_key = _recover_managed_external_otp_key(root, plan=verified)
                existing_otp_key = live_otp_key if live_otp_key is not None else managed_otp_key
                effective_otp_key = compose_gen._dl28_select_otp_key(
                    existing_key=existing_otp_key,
                    provided=values.get('megaui.feishu.otp_hmac_key'),
                    key_provenance=(state.get('provenance') or {}).get(schema.FEISHU_OTP_KEY),
                )
                need_otp_write = (live_otp_key is None) or (effective_otp_key != live_otp_key)
            except schema.ConfigError as exc:
                raise Refusal(exc.code, getattr(exc, 'message', None), getattr(exc, 'key', None)) from exc
        _apply_external_compose_overrides(state, model, explicit_otp_key=effective_otp_key, plan=verified)
        _validate_live_files(root, dest=live_compose_path)
        excluded = _excluded_external_services(values)
        _validate_external_volume_ownership(project, model, excluded_services=excluded)
        excluded_cids = _excluded_external_container_ids(project, excluded)
        existing = inspect_model_storage(project, model, values, excluded_services=excluded)
        env = prepare(root, values, existing, address, dry_run=True, verified=verified)
        env_full = _resolve_web_secrets(root, model, env, values, provenance=state.get('provenance'))
        retire = (MANAGED_ENV_SERVICES | {'mega2-migrator'}) - set(env_full)
        stage_path = root / EXTERNAL_STAGE_DIR
        stage_compose = render(stage_path, model, env_full, values, verified=verified)
        stage_compose_text = json.dumps(stage_compose, ensure_ascii=False, indent=2) + '\n'
        if len(stage_compose_text.encode('utf-8')) > 8 * 1048576:
            raise Refusal('UNSAFE_CREDENTIAL_FILE')
        live_compose = render(root, model, env_full, values, verified=verified)
        live_compose_text = json.dumps(live_compose, ensure_ascii=False, indent=2) + '\n'
        if len(live_compose_text.encode('utf-8')) > 8 * 1048576:
            raise Refusal('UNSAFE_CREDENTIAL_FILE')
        _cleanup_external_stage(root)
        private_root(stage_path, create=True)
        try:
            publish(stage_path, env_full)
            stage_compose_path = stage_path / 'deploy-local.compose.yml'
            atomic_write(stage_compose_path, stage_compose_text)
            quiet(['docker', 'compose', '-p', project, '-f', str(stage_compose_path), 'config', '--quiet'])
        finally:
            _cleanup_external_stage(root)
        if needs_otp and not need_otp_write and not (priv_dir.exists() or priv_dir.is_symlink()):
            raise Refusal(
                'OTP_GENERATION_MISMATCH',
                'OTP key changed concurrently before external publication.',
                schema.FEISHU_OTP_KEY,
            )
        otp_ctx = compose_gen._dl28_otp_lock(priv_dir, create=bool((not needs_otp) or need_otp_write))
        try:
            with otp_ctx:
                if priv_dir.exists() or priv_dir.is_symlink():
                    compose_gen._dl28_recover_pending_commit(priv_dir)
                if needs_otp:
                    compose_gen._dl28_assert_safe_path(otp_key_path)
                    live_exists = otp_key_path.exists() or otp_key_path.is_symlink()
                    cur_sha = compose_gen._dl28_file_sha256(otp_key_path) or '' if live_exists else ''
                    if cur_sha != pre_otp_sha or ((not need_otp_write) and (not live_exists)):
                        raise Refusal(
                            'OTP_GENERATION_MISMATCH',
                            'OTP key changed concurrently before external publication.',
                            schema.FEISHU_OTP_KEY,
                        )
                prior_gen_doc = _read_generation(root)
                is_reinstall = bool(
                    isinstance(prior_gen_doc, dict)
                    and prior_gen_doc.get('complete') is True
                    and isinstance(prior_gen_doc.get('files'), list)
                    and bool(prior_gen_doc['files'])
                    and all(isinstance(fn, str) for fn in prior_gen_doc['files'])
                )
                snapshot = _snapshot_live_generation(root, live_compose_path)
                tx_path = root / FIRST_PUBLISH_TX
                website_init_pending_path = root / WEBSITE_INIT_PENDING
                pub_tx_path = root / PUBLISH_TX
                snap_path = root / PUBLISH_COMPOSE_SNAP
                gen_path = root / GENERATION_FILE
                owned_envs = {f'{name}.env' for name in (set(env_full) | set(retire))}
                committed = False
                live_mutation_started = False
                otp_live_written = False
                had_first_tx = os.path.lexists(tx_path)
                had_website_pending = os.path.lexists(website_init_pending_path)
                needs_website_init_pending = bool(
                    verified['mode'] == 'megaui'
                    and not verified['prebuilt']
                    and (verified.get('web_exists') is False or had_website_pending)
                )
                try:
                    has_managed_env = any((root / fn).exists() or (root / fn).is_symlink() for fn in MANAGED_ENV_FILENAMES)
                    if (not saved_values(root, validate_dsns=False) and not has_managed_env) or had_first_tx:
                        _write_atomic_raw(
                            tx_path,
                            json.dumps(
                                {
                                    'mode': values['deployment.mode'],
                                    'services': sorted(env_full),
                                    'business': {k: list(v) for k, v in verified['business'].items()},
                                },
                                sort_keys=True,
                            ),
                        )
                    compose_present = live_compose_path in snapshot
                    compose_sha = None
                    compose_bytes = 0
                    if compose_present:
                        compose_raw = snapshot[live_compose_path]
                        compose_bytes_data = compose_raw if isinstance(compose_raw, (bytes, bytearray)) else compose_raw.encode('utf-8')
                        _write_atomic_raw(snap_path, compose_bytes_data)
                        compose_sha = hashlib.sha256(compose_bytes_data).hexdigest()
                        compose_bytes = len(compose_bytes_data)
                    _remove_publish_snaps(root)
                    snap_dir = root / PUBLISH_SNAP_DIR
                    file_digests = {}
                    snap_files = {p.name: content for p, content in snapshot.items() if p != live_compose_path}
                    if snap_files:
                        private_root(snap_dir, create=True)
                        for fname, content in sorted(snap_files.items()):
                            f_raw = content if isinstance(content, (bytes, bytearray)) else content.encode('utf-8')
                            _write_atomic_raw(snap_dir / fname, f_raw)
                            file_digests[fname] = {
                                'sha256': hashlib.sha256(f_raw).hexdigest(),
                                'bytes': len(f_raw),
                            }
                    publication_id = secrets.token_hex(16)
                    # Bind the exact post-publication env bytes and the new Compose
                    # bytes to this transaction before any live file is written, so
                    # commit recognition can refuse a shortened manifest or a
                    # truncated/stale live Compose file later.
                    expected_env_sha = {}
                    for svc_name, svc_data in env_full.items():
                        env_text = ''.join(f'{key}={checked(value)}\n' for key, value in sorted(svc_data.items()))
                        expected_env_sha[f'{svc_name}.env'] = hashlib.sha256(env_text.encode('utf-8')).hexdigest()
                    live_compose_raw = live_compose_text.encode('utf-8')
                    pub_record = {
                        'version': 1,
                        'kind': 'reinstall' if is_reinstall else 'first-install',
                        'publication_id': publication_id,
                        'phase': 'committing',
                        'compose_path': str(live_compose_path),
                        'compose_present': compose_present,
                        'compose_sha256': compose_sha,
                        'compose_bytes': compose_bytes,
                        'expected_live_compose_sha256': hashlib.sha256(live_compose_raw).hexdigest(),
                        'expected_live_compose_bytes': len(live_compose_raw),
                        'owned_envs': sorted(owned_envs),
                        'file_digests': file_digests,
                        'expected_env_sha256': expected_env_sha,
                    }
                    post_otp_bytes = None
                    post_otp_sha = None
                    if needs_otp:
                        if need_otp_write:
                            post_otp_bytes = (effective_otp_key + '\n').encode('utf-8')
                            post_otp_sha = hashlib.sha256(post_otp_bytes).hexdigest()
                        else:
                            # Reused keys keep their live bytes, including a
                            # missing LF or a CRLF ending. Journal that raw digest.
                            if not isinstance(prior_otp_sha, str) or not prior_otp_sha:
                                raise Refusal('INVALID_PUBLISH_RECORD', 'Reused OTP key digest is missing.')
                            post_otp_bytes = prior_otp_bytes
                            post_otp_sha = prior_otp_sha
                        # Every active Feishu publication journals the expected key
                        # digest, including a reused key that rollback does not own.
                        pub_record['expected_otp_key_sha256'] = post_otp_sha
                        if need_otp_write:
                            pub_record['otp_rollback'] = {
                                'publication_id': publication_id,
                                'present': prior_otp_bytes is not None,
                                'prior_b64': base64.b64encode(prior_otp_bytes).decode('ascii') if prior_otp_bytes is not None else None,
                                'prior_sha256': prior_otp_sha,
                                'post_sha256': post_otp_sha,
                                'prior_owner': prior_otp_owner,
                            }
                    _write_atomic_raw(pub_tx_path, json.dumps(pub_record, sort_keys=True))
                    sync_dir(root)
                    live_mutation_started = True
                    if needs_otp:
                        if need_otp_write:
                            otp_live_written = True
                            compose_gen._dl28_write_otp_owner(
                                priv_dir,
                                writer_id=publication_id,
                                key_sha256=post_otp_sha,
                            )
                            compose_gen._dl28_write_bytes_atomic(otp_key_path, post_otp_bytes, 0o600)
                        else:
                            if stat.S_IMODE(otp_key_path.lstat().st_mode) != 0o600:
                                os.chmod(otp_key_path, 0o600)
                                compose_gen._dl28_fsync_dir(priv_dir)
                    is_ext_prebuilt = bool(verified['mode'] == 'megaui' and verified['prebuilt'])
                    publish(root, env_full, retire=retire, mark_complete=False, prebuilt=is_ext_prebuilt, database_mode='external')
                    sync_dir(root)
                    atomic_write(live_compose_path, live_compose_text)
                    if needs_website_init_pending:
                        atomic_write(
                            website_init_pending_path,
                            json.dumps(
                                {
                                    'version': 1,
                                    'mode': 'megaui',
                                    'prebuilt': False,
                                    'business_megaui': list(verified['business']['megaui']),
                                    'migrator_role': verified['roles']['migrator'],
                                    'admin_role': verified['roles']['db_init_admin'],
                                    'cluster': list(pg_parts(verified['urls']['migrator'])[2]),
                                },
                                sort_keys=True,
                            ),
                        )
                    sync_dir(root)
                    done_doc = _read_generation(root) or {'version': 1, 'files': sorted(f'{name}.env' for name in env_full)}
                    done_doc['complete'] = True
                    done_doc['database_mode'] = 'external'
                    done_doc['publication_id'] = publication_id
                    if is_ext_prebuilt:
                        done_doc['prebuilt'] = True
                    else:
                        done_doc.pop('prebuilt', None)
                    atomic_write(gen_path, json.dumps(done_doc) + '\n')
                    sync_dir(root)
                    committed = True
                except BaseException:
                    if not committed:
                        if live_mutation_started:
                            pub_record['phase'] = 'rolling_back'
                            _write_atomic_raw(pub_tx_path, json.dumps(pub_record, sort_keys=True))
                            sync_dir(root)
                            restore_exc = None
                            try:
                                _restore_live_generation(root, live_compose_path, snapshot, owned_envs=owned_envs)
                            except BaseException as exc:
                                restore_exc = exc
                            if otp_live_written and 'otp_rollback' in pub_record:
                                _restore_external_otp_key(root, pub_record['otp_rollback'], lock_held=True)
                            if restore_exc is not None:
                                raise restore_exc
                        elif not had_first_tx:
                            tx_path.unlink(missing_ok=True)
                        if not had_website_pending:
                            website_init_pending_path.unlink(missing_ok=True)
                        pub_tx_path.unlink(missing_ok=True)
                        snap_path.unlink(missing_ok=True)
                        _remove_publish_snaps(root)
                        sync_dir(root)
                    raise
                _cleanup_committed_publication(root)
        except compose_gen.ConfigError as exc:
            raise Refusal(exc.code, getattr(exc, 'message', None), getattr(exc, 'key', None)) from exc
        if excluded_cids:
            quiet(['docker', 'rm', '-f', *excluded_cids])
        try:
            subprocess.run(
                ['docker', 'compose', '-p', project, '-f', str(live_compose_path), 'up', '-d', '--wait'],
                check=True,
                capture_output=True,
            )
        except subprocess.CalledProcessError as exc:
            tail = _format_compose_up_stderr(
                exc.stderr or exc.output,
                secrets=_collect_compose_up_secrets(values, env_full),
            )
            exc.stderr = tail.encode('utf-8') if isinstance(exc.stderr, (bytes, bytearray)) else tail
            if tail:
                exc._redacted_stderr_tail = tail
            raise
        if os.path.lexists(website_init_pending_path):
            website_init_pending_path.unlink()
            sync_dir(root)
        _persist_external_topology_state(
            state,
            saved_path=saved_path,
            state_saver=state_saver,
            environ=environ,
            unset_keys=unset_keys,
        )


def cli(args):
    state, root = cli_state(args)
    pre_wal_tx = _observe_pending_wal_tx(root)
    if pre_wal_tx:
        state['_pre_wal_tx'] = pre_wal_tx
    values = state['values']
    dry = bool(values['deployment.dry_run'])
    is_print = '--print-config' in args
    is_regen = bool(state.get('regenerate_secrets'))
    is_resume = bool(values.get('deployment.resume_secrets_rotation'))
    is_external = values.get('database.mode') == 'external'
    has_pending = _has_pending_wal(root)
    if not (is_print or dry or is_regen or is_resume or is_external or has_pending):
        if values.get('deployment.non_interactive') and _completed_generation_for_target(root, values):
            return regenerate_from_state(state, dry_run=False)
        raise Refusal('UNKNOWN_ARGUMENT')
    private_root(root)
    if is_external and not (is_regen or is_resume) and ((is_print or dry) or not has_pending):
        external_plan(values, values['deployment.mode'], needs_mega2_migration=_compose_has_mega2_migrator(values))
    if is_external and dry:
        from . import options_schema as schema
        if is_regen or is_resume:
            regenerate_from_state(state, dry_run=True)
        else:
            if root.exists() or root.is_symlink():
                private_root(root, create=False)
            _validate_external_mode_scope(values)
            if root.exists() and ((root / 'postgres.env').exists() or _has_pending_wal(root)):
                raise Refusal('EXTERNAL_PG_STATE_CONFLICT')
            verified = _verify_external_with_migrator(values)
            ext_model = _validate_external_mode_compose(values, require_source=True, include_yaml_volumes=True, state=state)
            _inspect_external_dry_run_storage(root, values, verified=verified, prepare_if_present=True, model=ext_model, state=state)
        print(schema.json_bytes(schema.state_document(state, redact=True)).decode('utf-8'), end='')
        return
    if is_print:
        from . import options_schema as schema
        print(schema.json_bytes(schema.state_document(state, redact=True)).decode('utf-8'), end='')
        return
    if dry:
        from . import options_schema as schema
        if is_regen or is_resume:
            regenerate_from_state(state, dry_run=True)
        elif (root.exists() or retained(values.get('paths.postgres_dir'))
              or retained(values.get('paths.rustfs_dir'))):
            prepare(root, values, False, local_pg_address(values, root), dry_run=True)
        print(schema.json_bytes(schema.state_document(state, redact=True)).decode('utf-8'), end='')
        return
    if is_regen or is_resume or has_pending:
        return regenerate_from_state(state, dry_run=False)
    return install_external_from_state(state)


def _wizard_context(args):
    root, mode, address, action, pgdata, rustfs, source, *rest = args
    if len(rest) > 1 or action not in ('create', 'keep', 'wipe'):
        raise Refusal('UNKNOWN_ARGUMENT' if len(rest) > 1 else 'INVALID_ACTION')
    dest = rest[0] if rest else None
    root = Path(root)
    values = {'deployment.mode': 'megaui' if mode == 'megaui' else 'storage-only',
              'paths.postgres_dir': pgdata, 'paths.rustfs_dir': rustfs,
              '_base_compose': os.environ.get('DL_BASE_COMPOSE') or None,
              '_ignore_legacy_files': os.environ.get('DL_IGNORE_LEGACY_FILES') or ''}
    wipe = (action == 'wipe')
    model = json.loads(read_regular_text(source)) if source else None
    has_retained_bind = retained(pgdata) or retained(rustfs) or (bool(model) and retained_mounts(model, values))
    return root, mode, address, action, values, wipe, model, has_retained_bind, dest


def _assert_managed_storage(root, model, has_retained_bind, mode='storage-only', wipe=False, address='postgres:5432', ignore_files=None):
    if wipe:
        _assert_wipe_allowed(model, has_retained_bind)
        return {}
    saved = saved_values(root, validate_dsns=False) if root.exists() else {}
    env_present = any(root.glob('*.env')) if root.exists() else False
    gen_doc = _read_generation(root) if root.exists() else None
    existing_volumes = inspect_volumes(root.name, model=model) or has_retained_bind
    if _is_disposable_incomplete_generation(root, existing=existing_volumes, has_retained_bind=has_retained_bind, gen_doc=gen_doc):
        return {}
    volume_bound = required('storage-only')
    if existing_volumes or has_retained_bind or saved or env_present or gen_doc is not None:
        if not generation_complete(root, mode, ignore_files=ignore_files):
            raise Refusal('UNMANAGED_VOLUME')
        if set(volume_bound) - saved.keys():
            raise Refusal('UNMANAGED_VOLUME')
        _assert_complete_service_envs(root, 'storage-only')
    _assert_complete_recorded_megaui(root, mode, saved)
    _validate_saved_dsns(root, saved, address=address)
    return saved


def preflight(args):
    """Refuse unmanaged volumes, legacy conflicts, or unsafe files without writing secrets."""
    root, _mode, address, action, values, wipe, model, has_retained_bind, dest = _wizard_context(args)
    _validate_live_files(root, dest=dest)
    pg_dsn('probe', 'mega2', address)
    if (root.exists() or root.is_symlink()) and _has_pending_wal(root):
        raise Refusal('ROTATION_PENDING')
    if wipe:
        if has_retained_bind:
            raise Refusal('UNMANAGED_VOLUME')
        return
    mode_name = values['deployment.mode']
    existing_volumes = inspect_volumes(root.name, model=model) or has_retained_bind
    model_web = _model_web_secrets(model) if mode_name == 'megaui' else {}
    saved = saved_values(root, validate_dsns=False) if root.exists() else {}
    env_present = any(root.glob('*.env')) if root.exists() else False
    gen_doc = _read_generation(root) if root.exists() else None
    if saved and generation_complete(root, mode_name, address=address):
        _assert_complete_recorded_megaui(root, mode_name, saved)
        _validate_saved_dsns(root, saved, address=address)
        return
    ignore_files = {item.strip() for item in (values.get('_ignore_legacy_files') or '').split(',') if item.strip()}
    if root.exists():
        _assert_required_push_token(root, mode_name, gen_doc=gen_doc, ignore_files=ignore_files)
    managed_complete = (
        isinstance(gen_doc, dict)
        and gen_doc.get('complete') is True
        and not gen_doc.get('adopted')
        and not _inline_legacy_secrets(root, ignore_files=ignore_files)
        and not any(
            name not in ignore_files and ((root / name).exists() or (root / name).is_symlink())
            for name in (*LEGACY, 'test-account.json', 'gateway.json')
        )
        and not _compose_has_service_keys(root / 'deploy-local.compose.yml')
    )
    if root.exists() and not managed_complete and _should_adopt_legacy(root, existing=existing_volumes, ignore_files=ignore_files):
        vals = legacy_values(root, mode=mode_name, base_compose=values.get('_base_compose'),
                             ignore_files=ignore_files, address=address)
        _validate_saved_dsns(root, saved, password=vals.get(PG), address=address)
        for k, v in saved.items():
            if k in vals and vals[k] != v:
                raise Refusal('CREDENTIAL_CONFLICT')
        for k, v in model_web.items():
            if (k in vals and vals[k] != v) or (k in saved and saved[k] != v):
                raise Refusal('CREDENTIAL_CONFLICT')
        if vals and not (set(required(mode_name)) - vals.keys()):
            return
        if saved or env_present or gen_doc is not None or vals:
            raise Refusal('LEGACY_CREDENTIAL_MISSING')
    _assert_managed_storage(root, model, has_retained_bind, mode=mode_name, wipe=False, address=address)


def _legacy_source_snapshot(root, ignore_files=None, *, mode=None, base_compose=None):
    _vals, sources = _legacy_read_with_sources(
        root, mode=mode, base_compose=base_compose, ignore_files=ignore_files
    )
    return sources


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


def _expected_env_otp_sha():
    if os.environ.get('DL28_OTP_EXPECT_PRE_ARMED') != '1':
        return None
    val = os.environ.get('DL28_OTP_EXPECT_PRE_SHA', '')
    if val != '' and not re.fullmatch(r'[0-9a-f]{64}', val):
        raise Refusal('OTP_GENERATION_MISMATCH', 'Invalid prepared OTP key digest.', 'megaui.feishu.otp_hmac_key')
    return val


@contextlib.contextmanager
def _staged_otp_lock(root):
    from . import compose_gen

    root_path = Path(root)
    priv_dir = root_path / 'private'
    has_priv = priv_dir.exists() or priv_dir.is_symlink()
    has_pub_tx = os.path.lexists(root_path / PUBLISH_TX)
    if has_priv:
        try:
            with compose_gen._dl28_publication_lock(priv_dir, create_otp=False) as inst_held:
                compose_gen._dl28_resolve_outstanding_publication(priv_dir, install_lock_held=inst_held)
                compose_gen._dl28_recover_pending_commit(priv_dir)
                yield True
        except compose_gen.ConfigError as exc:
            raise Refusal(exc.code, getattr(exc, 'message', None), getattr(exc, 'key', None)) from exc
    elif has_pub_tx:
        try:
            compose_gen._dl28_resolve_outstanding_publication_only(root_path)
            yield False
        except compose_gen.ConfigError as exc:
            raise Refusal(exc.code, getattr(exc, 'message', None), getattr(exc, 'key', None)) from exc
    else:
        yield False


def _live_otp_sha256(root):
    from . import compose_gen

    priv_dir = Path(root) / 'private'
    otp_file = priv_dir / 'ENTERPRISE_OTP_HMAC_KEY'
    if not (priv_dir.exists() or priv_dir.is_symlink()):
        return ''
    try:
        compose_gen._dl28_assert_safe_path(priv_dir)
        if not (otp_file.exists() or otp_file.is_symlink()):
            return ''
        _, handle = compose_gen._dl28_open_regular(otp_file, binary=True)
        with handle:
            raw = handle.read()
    except compose_gen.ConfigError as exc:
        raise Refusal(exc.code, getattr(exc, 'message', None), getattr(exc, 'key', None)) from exc
    return hashlib.sha256(raw).hexdigest()


def _live_otp_key(root):
    from . import compose_gen

    priv_dir = Path(root) / 'private'
    otp_file = priv_dir / 'ENTERPRISE_OTP_HMAC_KEY'
    if not (priv_dir.exists() or priv_dir.is_symlink()):
        return None
    try:
        compose_gen._dl28_assert_safe_path(priv_dir)
        if not (otp_file.exists() or otp_file.is_symlink()):
            return None
        return compose_gen._dl28_read_existing_otp_key(otp_file)
    except compose_gen.ConfigError as exc:
        raise Refusal(exc.code, getattr(exc, 'message', None), getattr(exc, 'key', None)) from exc


def _assert_live_otp_sha(root, expected_sha, *, context='staged credential operation'):
    actual_sha = _live_otp_sha256(root)
    if not hmac.compare_digest(actual_sha, expected_sha):
        raise Refusal(
            'OTP_GENERATION_MISMATCH',
            f'OTP key changed concurrently before {context}.',
            'megaui.feishu.otp_hmac_key',
        )


def _staged_expected_otp_sha(root, meta, staged_env):
    staged_otp = (staged_env.get('megaui-next') or {}).get('ENTERPRISE_OTP_HMAC_KEY')
    meta_otp_sha = meta.get('otp_key_sha256') if isinstance(meta, dict) else None
    env_exp_sha = _expected_env_otp_sha()
    if meta_otp_sha is not None and (
        not isinstance(meta_otp_sha, str) or (meta_otp_sha != '' and not re.fullmatch(r'[0-9a-f]{64}', meta_otp_sha))
    ):
        raise Refusal('INVALID_SERVICE_ENV')
    if meta_otp_sha is not None and env_exp_sha is not None and not hmac.compare_digest(env_exp_sha, meta_otp_sha):
        raise Refusal(
            'OTP_GENERATION_MISMATCH',
            'Prepared OTP key digest changed before staged operation.',
            'megaui.feishu.otp_hmac_key',
        )
    if staged_otp is not None:
        if not meta_otp_sha:
            raise Refusal(
                'OTP_GENERATION_MISMATCH',
                'Staged OTP key does not match bound OTP generation digest.',
                'megaui.feishu.otp_hmac_key',
            )
        live_key = _live_otp_key(root)
        if live_key is None or not hmac.compare_digest(live_key, staged_otp):
            raise Refusal(
                'OTP_GENERATION_MISMATCH',
                'Staged OTP key does not match live OTP key.',
                'megaui.feishu.otp_hmac_key',
            )
        return meta_otp_sha
    return meta_otp_sha if meta_otp_sha is not None else env_exp_sha


def _verify_staged_candidate(stage_path, root, model, values, address, wipe, saved, dest,
                             *, require_dest_is_candidate=True):
    mode = values['deployment.mode']
    needed = required(mode)
    expected_services = set(service_env(mode, {k: 'probe' for k in needed}, address))
    for extra in sorted((MANAGED_ENV_SERVICES | set(RETIRED_MEGAUI_ALIASES)) - expected_services):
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
        if (not os.path.isabs(meta_stage_path)
                or _canonical_file_path(dest_abs) != _canonical_file_path(meta_stage_path)):
            raise Refusal('CREDENTIAL_CONFLICT')
        _assert_safe_path(meta_stage_path)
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

    expected_env = _resolve_web_secrets(root, model, service_env(mode, cand_values, address), values)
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
    expected_otp_sha = _staged_expected_otp_sha(root, meta, staged_env)
    if expected_otp_sha is not None:
        _assert_live_otp_sha(root, expected_otp_sha, context='staged verification')
    return staged_env, live_compose_text, meta


def stage_candidate(args):
    if len(args) != 9:
        raise Refusal('UNKNOWN_ARGUMENT')
    root, _mode, address, action, values, wipe, model, has_retained_bind, dest = _wizard_context(args[:8])
    if model is None or not dest:
        raise Refusal('UNKNOWN_ARGUMENT')
    stage_path = Path(args[8])
    _validate_live_files(root, dest=dest)
    if _has_pending_wal(root):
        raise Refusal('ROTATION_PENDING')
    private_root(stage_path, create=True)
    mode_name = values['deployment.mode']
    staged_legacy_vals = None
    staged_legacy_sources = None
    if wipe:
        _assert_wipe_allowed(model, has_retained_bind)
        env = ensure_project_secrets(
            root,
            mode_name,
            {},
            existing=False,
            pgdata=values.get('paths.postgres_dir'),
            dry_run=True,
            address=address,
            wipe=True,
            rustfs=values.get('paths.rustfs_dir'),
        )
        is_adopted = False
        adopted_fresh = False
    else:
        existing_volumes = inspect_volumes(root.name, model=model) or has_retained_bind
        gen_doc = _read_generation(root) if root.exists() else None
        disposable_incomplete = _is_disposable_incomplete_generation(
            root, existing=existing_volumes, has_retained_bind=has_retained_bind, gen_doc=gen_doc
        )
        saved = {} if (disposable_incomplete or not root.exists()) else saved_values(root)
        ignore_files = {item.strip() for item in (values.get('_ignore_legacy_files') or '').split(',') if item.strip()}
        will_adopt = (
            not disposable_incomplete
            and not (saved and generation_complete(root, mode_name, address=address, ignore_files=ignore_files))
            and root.exists()
            and (_should_adopt_legacy(root, existing=existing_volumes, ignore_files=ignore_files, raise_on_probe_error=True) or bool(saved))
        )
        adopted_fresh = bool(will_adopt)
        if adopted_fresh:
            staged_legacy_vals, staged_legacy_sources = _legacy_read_with_sources(
                root,
                mode=mode_name,
                base_compose=values.get('_base_compose'),
                ignore_files=ignore_files,
                address=address,
            )
            values['_strict_web_conflict'] = True
        env = apply_local(root, values, existing_volumes, address, dry_run=True, wipe=False, model=model)
        is_adopted = True if will_adopt else (False if disposable_incomplete else bool(gen_doc and gen_doc.get('adopted')))
        if adopted_fresh:
            post_vals, post_sources = _legacy_read_with_sources(
                root,
                mode=mode_name,
                base_compose=values.get('_base_compose'),
                ignore_files=ignore_files,
                address=address,
            )
            if set(staged_legacy_sources) - set(post_sources) or set(staged_legacy_vals) - set(post_vals):
                raise Refusal('LEGACY_CREDENTIAL_MISSING')
            if post_sources != staged_legacy_sources or post_vals != staged_legacy_vals:
                raise Refusal('CREDENTIAL_CONFLICT')
    with _staged_otp_lock(root):
        env_full = _resolve_web_secrets(root, model, env, values)
        staged_otp = (env_full.get('megaui-next') or {}).get('ENTERPRISE_OTP_HMAC_KEY')
        env_exp_sha = _expected_env_otp_sha()
        live_sha = _live_otp_sha256(root)
        if env_exp_sha is not None and not hmac.compare_digest(env_exp_sha, live_sha):
            raise Refusal(
                'OTP_GENERATION_MISMATCH',
                'OTP key changed concurrently before staging.',
                'megaui.feishu.otp_hmac_key',
            )
        if staged_otp is not None:
            live_key = _live_otp_key(root)
            if live_key is None or not hmac.compare_digest(live_key, staged_otp):
                raise Refusal(
                    'OTP_GENERATION_MISMATCH',
                    'Staged OTP key does not match live OTP key.',
                    'megaui.feishu.otp_hmac_key',
                )
            expected_otp_sha = live_sha
        else:
            expected_otp_sha = env_exp_sha
        publish(stage_path, env_full, retire=((MANAGED_ENV_SERVICES | set(RETIRED_MEGAUI_ALIASES)) - set(env_full)), adopted=is_adopted)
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
            'mode': mode_name,
            'wipe': wipe,
            'address': address,
            'adopted': is_adopted,
            'adopted_fresh': adopted_fresh,
            'services': sorted(env_full),
            'env_sha256': env_sha256,
            'live_compose_sha256': live_compose_sha256,
            'stage_compose_sha256': stage_compose_sha256,
            'stage_compose_path': str(Path(os.path.abspath(os.fspath(dest)))),
        }
        if expected_otp_sha is not None:
            meta['otp_key_sha256'] = expected_otp_sha
        if staged_legacy_vals is not None:
            meta['legacy_fields'] = {
                k: hashlib.sha256(v.encode('utf-8')).hexdigest()
                for k, v in staged_legacy_vals.items()
            }
        if staged_legacy_sources is not None:
            meta['legacy_sources'] = staged_legacy_sources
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
    if _has_pending_wal(root):
        raise Refusal('ROTATION_PENDING')
    mode_name = values['deployment.mode']
    try:
        meta_peek = json.loads(read_private(stage_path / 'stage-meta.json') or '')
        if not isinstance(meta_peek, dict):
            meta_peek = {}
    except ValueError:
        meta_peek = {}
    ignore_files = {item.strip() for item in (values.get('_ignore_legacy_files') or '').split(',') if item.strip()}
    if wipe:
        _assert_wipe_allowed(model, has_retained_bind)
        if check_existing_volumes and inspect_volumes(root.name, model=model):
            raise Refusal('UNMANAGED_VOLUME')
        saved = {}
        publish_adopted = False
        vals = None
    elif meta_peek.get('adopted_fresh') or (meta_peek.get('adopted') and not (root.exists() and generation_complete(root, mode_name, address=address, ignore_files=ignore_files))):
        if meta_peek.get('adopted_fresh') and root.exists() and generation_complete(root, mode_name, address=address, ignore_files=ignore_files):
            raise Refusal('CREDENTIAL_CONFLICT')
        saved = saved_values(root, validate_dsns=False) if root.exists() else {}
        vals, cur_sources = _legacy_read_with_sources(
            root,
            mode=mode_name,
            base_compose=values.get('_base_compose'),
            ignore_files=ignore_files,
            address=address,
        )
        _validate_saved_dsns(root, saved, password=vals.get(PG) or saved.get(PG), address=address)
        if set(required(mode_name)) - vals.keys():
            raise Refusal('LEGACY_CREDENTIAL_MISSING')
        if meta_peek.get('adopted_fresh') and ('legacy_sources' not in meta_peek or 'legacy_fields' not in meta_peek):
            raise Refusal('INVALID_SERVICE_ENV')
        if 'legacy_sources' in meta_peek:
            meta_sources = meta_peek['legacy_sources']
            if set(meta_sources) - set(cur_sources):
                raise Refusal('LEGACY_CREDENTIAL_MISSING')
            if cur_sources != meta_sources:
                raise Refusal('CREDENTIAL_CONFLICT')
        if 'legacy_fields' in meta_peek:
            cur_fields = {k: hashlib.sha256(v.encode('utf-8')).hexdigest() for k, v in vals.items()}
            meta_fields = meta_peek['legacy_fields']
            if set(meta_fields) - set(cur_fields):
                raise Refusal('LEGACY_CREDENTIAL_MISSING')
            if cur_fields != meta_fields:
                raise Refusal('CREDENTIAL_CONFLICT')
        for k, v in saved.items():
            if k in vals and vals[k] != v:
                raise Refusal('CREDENTIAL_CONFLICT')
        publish_adopted = True
    else:
        saved = _assert_managed_storage(root, model, has_retained_bind, mode=mode_name, wipe=False, address=address, ignore_files=ignore_files)
        publish_adopted = True if meta_peek.get('adopted') else None
        vals = None
    staged_env, live_compose_text, meta = _verify_staged_candidate(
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
    if vals is not None:
        for svc, mapping in BINDINGS.items():
            if svc not in staged_env:
                continue
            for env_key, opt_key in mapping.items():
                if opt_key in vals and env_key in staged_env[svc] and staged_env[svc][env_key] != vals[opt_key]:
                    raise Refusal('CREDENTIAL_CONFLICT')
    if not wipe and saved:
        for svc, mapping in BINDINGS.items():
            if svc not in staged_env:
                continue
            for env_key, opt_key in mapping.items():
                if opt_key in (PG, ACCESS, S3) and opt_key in saved and env_key in staged_env[svc]:
                    if staged_env[svc][env_key] != saved[opt_key]:
                        raise Refusal('CREDENTIAL_CONFLICT')
    existing_volumes = False if wipe else (inspect_volumes(root.name, model=model) or has_retained_bind)
    return root, dest, wipe, staged_env, live_compose_text, publish_adopted, existing_volumes, has_retained_bind, _staged_expected_otp_sha(root, meta, staged_env)


def verify_staged(args):
    if len(args) != 9:
        raise Refusal('UNKNOWN_ARGUMENT')
    root = Path(args[0])
    private_root(root, create=False)
    with _staged_otp_lock(root):
        _run_staged_verification(args, check_existing_volumes=False, require_dest_is_candidate=True)


def commit_staged(args):
    pending = False
    if args and args[-1] == '--pending':
        pending = True
        args = args[:-1]
    if len(args) != 9:
        raise Refusal('UNKNOWN_ARGUMENT')
    root = Path(args[0])
    private_root(root, create=False)
    with _staged_otp_lock(root) as lock_held:
        root, dest, wipe, staged_env, live_compose_text, publish_adopted, existing_volumes, has_retained_bind, expected_otp_sha = _run_staged_verification(
            args, check_existing_volumes=True, require_dest_is_candidate=False
        )
        disposable_retire = False
        if not wipe and root.exists():
            gen_doc = _read_generation(root)
            disposable_retire = _is_disposable_incomplete_generation(
                root, existing=existing_volumes, has_retained_bind=has_retained_bind, gen_doc=gen_doc
            )
        retire = ((MANAGED_ENV_SERVICES | set(RETIRED_MEGAUI_ALIASES)) - set(staged_env)) if (wipe or disposable_retire) else ()
        pending_compose_services = None
        if pending:
            mode_arg = args[1] if len(args) > 1 else ''
            expected_svcs = set(CORE_SERVICES)
            if mode_arg == 'megaui' or any(svc in staged_env for svc in MEGAUI_SERVICES):
                expected_svcs.update(MEGAUI_SERVICES)
            declared_svcs, _, _ = _parse_compose_layers(live_compose_text, allow_base_defaults=False)
            pending_compose_services = sorted(set(declared_svcs) & expected_svcs)
        publish(
            root,
            staged_env,
            retire=retire,
            adopted=publish_adopted,
            mark_complete=False,
            pending_publication=pending,
            pending_compose_services=pending_compose_services,
            pending_otp_key_sha256=expected_otp_sha if pending else None,
        )
        atomic_write(dest, live_compose_text)
        sync_dir(root)
        dest_parent = Path(dest).parent
        if dest_parent != root and dest_parent.exists():
            sync_dir(dest_parent)
        if not pending:
            _mark_generation_complete(root)
    if not lock_held and expected_otp_sha is not None and ((root / 'private').exists() or (root / 'private').is_symlink()):
        with _staged_otp_lock(root):
            _assert_live_otp_sha(root, expected_otp_sha, context='commit')


def finalize_staged(args):
    if len(args) not in (2, 3, 4):
        raise Refusal('UNKNOWN_ARGUMENT')
    root = Path(args[0])
    mode_arg = args[1]
    mode = 'megaui' if mode_arg == 'megaui' else ('storage-only' if mode_arg in ('storage', 'storage-only') else None)
    if mode is None:
        raise Refusal('INVALID_MODE')
    override_file = Path(args[2]) if len(args) >= 3 and args[2] else (root / 'deploy-local.compose.yml')
    address = args[3] if len(args) == 4 and args[3] else None
    private_root(root, create=False)
    _validate_live_files(root, dest=override_file)
    with _staged_otp_lock(root):
        doc = _read_generation(root)
        if not isinstance(doc, dict) or not isinstance(doc.get('files'), list) or not doc.get('files'):
            raise Refusal('UNMANAGED_VOLUME')
        recorded_otp_sha = doc.get('managed_otp_key_sha256')
        if recorded_otp_sha is not None:
            if not isinstance(recorded_otp_sha, str) or (recorded_otp_sha != '' and not re.fullmatch(r'[0-9a-f]{64}', recorded_otp_sha)):
                raise Refusal('CREDENTIAL_CONFLICT')
            _assert_live_otp_sha(root, recorded_otp_sha, context='finalization')
        env_exp_sha = _expected_env_otp_sha()
        if env_exp_sha is not None:
            if recorded_otp_sha is not None and not hmac.compare_digest(env_exp_sha, recorded_otp_sha):
                raise Refusal(
                    'OTP_GENERATION_MISMATCH',
                    'Prepared OTP key digest does not match committed generation.',
                    'megaui.feishu.otp_hmac_key',
                )
            _assert_live_otp_sha(root, env_exp_sha, context='finalization')
        expected_services = set(CORE_SERVICES)
        if mode == 'megaui':
            expected_services.update(MEGAUI_SERVICES)
        if set(f'{svc}.env' for svc in expected_services) - set(doc['files']):
            raise Refusal('INVALID_SERVICE_ENV')
        saved = saved_values(root)
        if set(required(mode)) - saved.keys():
            raise Refusal('UNMANAGED_VOLUME')
        req_env = service_env(mode, {k: 'probe' for k in required(mode)})
        published_ports = _compose_pg_expected_ports(override_file)
        for svc in sorted(expected_services):
            svc_path = root / f'{svc}.env'
            if not os.path.lexists(svc_path):
                raise Refusal('INVALID_SERVICE_ENV')
            pairs = read_env(svc_path)
            if set(req_env[svc]) - pairs.keys():
                raise Refusal('INVALID_SERVICE_ENV')
            if svc == 'megaui-next' and 'ENTERPRISE_OTP_HMAC_KEY' in pairs:
                live_key = _live_otp_key(root)
                if live_key is None or not hmac.compare_digest(live_key, pairs['ENTERPRISE_OTP_HMAC_KEY']):
                    raise Refusal(
                        'OTP_GENERATION_MISMATCH',
                        'Published OTP key does not match live OTP key.',
                        'megaui.feishu.otp_hmac_key',
                    )
            for env_key, opt_key in BINDINGS.get(svc, {}).items():
                if opt_key in saved and env_key in pairs and pairs[env_key] != saved[opt_key]:
                    raise Refusal('CREDENTIAL_CONFLICT')
            for env_key in req_env[svc]:
                if env_key in DB_KEYS:
                    expected_db = EXPECTED_DB_BY_SERVICE_KEY.get((svc, env_key))
                    if published_ports:
                        addr_host = urlsplit('//' + str(address)).hostname if address else None
                        pass_addr = address if (addr_host and (addr_host.lower() == 'postgres' or not _is_local_pg_host(addr_host))) else None
                        dsn_ok = _runtime_dsn_matches(pairs[env_key], saved[PG], database=expected_db, address=pass_addr, published_ports=published_ports)
                    elif address:
                        dsn_ok = local_dsn_matches(pairs[env_key], saved[PG], address=address, database=expected_db)
                    else:
                        dsn_ok = local_dsn_matches(pairs[env_key], saved[PG], database=expected_db)
                    if not dsn_ok:
                        raise Refusal('CREDENTIAL_CONFLICT')
        ovr_text = read_private(override_file)
        declared_svcs, env_files_by_svc, env_vars_by_svc = _parse_compose_layers(ovr_text, allow_base_defaults=False)
        if any(key in SERVICE_KEYS for items in env_vars_by_svc.values() for key, _v in items):
            raise Refusal('CREDENTIAL_CONFLICT')
        root_canon = _canonical_path(root)
        matched_svcs = set()
        for svc in declared_svcs:
            raw_spec = env_files_by_svc.get(svc)
            entries = _resolve_env_file_specs(raw_spec, root=root, norm_svc=svc) if raw_spec is not None else []
            if svc in expected_services:
                if not _is_canonical_service_env_entry(entries, root_canon, svc):
                    raise Refusal('CREDENTIAL_CONFLICT')
                matched_svcs.add(svc)
            elif entries:
                raise Refusal('CREDENTIAL_CONFLICT')
        required_runtime_svcs = {'postgres', 'rustfs', 'mega2'}
        if mode == 'megaui':
            required_runtime_svcs |= {'megaui-next', 'megaui-collab'}
        pending_svcs = doc.get('pending_compose_services')
        if isinstance(pending_svcs, list) and pending_svcs and all(isinstance(s, str) for s in pending_svcs):
            expected_compose_svcs = set(pending_svcs)
        else:
            expected_compose_svcs = expected_services
        if (required_runtime_svcs - matched_svcs) or matched_svcs != expected_compose_svcs:
            raise Refusal('CREDENTIAL_CONFLICT')
        gw_path = root / 'gateway.json'
        if os.path.lexists(gw_path):
            gw_text = read_private(gw_path)
            for _svc, key, _val, _is_raw in _compose_layer_items(gw_text, allow_base_defaults=False, root=root, resolve_env_files=True):
                if key in SERVICE_KEYS:
                    raise Refusal('CREDENTIAL_CONFLICT')
        ovr_parent = Path(override_file).parent
        if ovr_parent != root and _canonical_path(ovr_parent) != root_canon and ovr_parent.exists():
            sync_dir(ovr_parent)
        sync_dir(root)
        if (doc.get('publication_pending') or doc.get('pending_env_sha256') is not None) and not _verified_pending_env_digests(root, doc):
            raise Refusal('CREDENTIAL_CONFLICT')
        recorded_pt_sha = doc.get('managed_push_token_sha256')
        if recorded_pt_sha is not None:
            actual_pt_sha = _managed_push_token_digest(root)
            if (
                not isinstance(recorded_pt_sha, str)
                or not re.fullmatch(r'[0-9a-f]{64}', recorded_pt_sha)
                or actual_pt_sha is None
                or not hmac.compare_digest(actual_pt_sha, recorded_pt_sha)
            ):
                raise Refusal('CREDENTIAL_CONFLICT')
        recorded_gw_sha = doc.get('managed_gateway_keys_sha256')
        if recorded_gw_sha is not None:
            if (
                not isinstance(recorded_gw_sha, dict)
                or not set(recorded_gw_sha).issubset(MANAGED_EPHEMERAL_GATEWAY_KEY_FILES)
                or any(not isinstance(v, str) or not re.fullmatch(r'[0-9a-f]{64}', v) for v in recorded_gw_sha.values())
            ):
                raise Refusal('CREDENTIAL_CONFLICT')
        for gw_name in MANAGED_EPHEMERAL_GATEWAY_KEY_FILES:
            if os.path.lexists(root / gw_name):
                exp_gw_sha = recorded_gw_sha.get(gw_name) if isinstance(recorded_gw_sha, dict) else None
                actual_gw_sha = _managed_key_file_digest(root, gw_name)
                if exp_gw_sha is None or actual_gw_sha is None or not hmac.compare_digest(actual_gw_sha, exp_gw_sha):
                    raise Refusal('CREDENTIAL_CONFLICT')
        _mark_generation_complete(root)


def wizard(args):
    root, _mode, address, action, values, wipe, model, has_retained_bind, dest = _wizard_context(args)
    private_root(root)
    if _has_pending_wal(root):
        raise Refusal('ROTATION_PENDING')
    if wipe:
        _assert_wipe_allowed(model, has_retained_bind)
        if inspect_volumes(root.name, model=model):
            raise Refusal('UNMANAGED_VOLUME')
        existing_volumes = False
    else:
        existing_volumes = (action != 'create') or inspect_volumes(root.name, model=model) or has_retained_bind
    if model is None:
        prepare(root, values, existing_volumes, address, wipe=wipe)
        return
    env, publish_adopted, should_retire = _prepare_with_meta(
        root, values, existing_volumes, address, dry_run=True, wipe=wipe, model=model
    )
    retire = ((MANAGED_ENV_SERVICES | set(RETIRED_MEGAUI_ALIASES)) - set(env)) if should_retire else ()
    _commit_model_tx(
        root,
        model,
        env,
        values,
        dest=dest,
        retire=retire,
        publish_all=True,
        adopted=publish_adopted,
    )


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
        elif args[0] == 'finalize-staged':
            finalize_staged(args[1:])
        elif args[0] == 'check-wiped':
            check_wiped(args[1:])
        elif args[0].startswith('-'):
            cli(args)
        else:
            raise Refusal('UNKNOWN_ARGUMENT')
    except Refusal as exc:
        err = {'code': exc.code}
        if exc.message:
            err['message'] = exc.message
        print(json.dumps({'error': err}), file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        err = {'code': 'COMPOSE_UP_FAILED'}
        detail = getattr(exc, '_redacted_stderr_tail', None)
        if detail:
            err['message'] = f'Failed to start external PostgreSQL deployment: {detail}'
        print(json.dumps({'error': err}), file=sys.stderr)
        return 2
    except Exception:
        print(json.dumps({'error': {'code': 'CREDENTIAL_OPERATION_FAILED'}}), file=sys.stderr)
        return 2
    return 0



_RUNTIME_SECRETS = []
_DECODE_LIMIT = 8
_ENCODE_DEPTH = 4
_URI_COMPONENT_SAFE = "!*'()~-_."


def register_runtime_secret(value):
    """Register every accepted secret, including very short ones.

    The schema accepts non-empty short values (for example a three character
    `megaui.smtp_password`). Dropping such a value here would let it reach the
    event queue, the log file and stdout in clear text, so no length floor is
    applied: every accepted secret is protected.
    """
    if not isinstance(value, str) or not value:
        return False
    if value not in _RUNTIME_SECRETS:
        _RUNTIME_SECRETS.append(value)
    return True


def clear_runtime_secrets():
    _RUNTIME_SECRETS.clear()


def runtime_secrets():
    return tuple(_RUNTIME_SECRETS)


_HEX = "0123456789abcdefABCDEF"


def _identity_map(text):
    return [(index, index + 1) for index in range(len(text))]


def _percent_decode_once(text):
    """Decode one percent-encoding layer. '+' stays '+'; CR bytes are skipped."""
    chars = []
    mapping = []
    index = 0
    limit = len(text)
    while index < limit:
        if text[index] == "\r":
            index += 1
            continue
        if (
            text[index] == "%"
            and index + 2 < limit
            and text[index + 1] in _HEX
            and text[index + 2] in _HEX
        ):
            raw = bytearray()
            start = index
            while (
                index + 2 < limit
                and text[index] == "%"
                and text[index + 1] in _HEX
                and text[index + 2] in _HEX
            ):
                raw.append(int(text[index + 1:index + 3], 16))
                index += 3
            try:
                decoded = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                # Decode the valid prefix even when the last code point is
                # split across pushes. Keep its escapes intact for tail matching.
                if exc.reason == "unexpected end of data":
                    prefix = raw[:exc.start].decode("utf-8")
                    pos = start
                    for ch in prefix:
                        end = pos + 3 * len(ch.encode("utf-8"))
                        chars.append(ch)
                        mapping.append((pos, end))
                        pos = end
                    chars.extend(text[pos:index])
                    mapping.extend((i, i + 1) for i in range(pos, index))
                    continue
                pos = start
                for byte in raw:
                    chars.append(chr(byte))
                    mapping.append((pos, pos + 3))
                    pos += 3
                continue
            byte_off = 0
            for ch in decoded:
                size = len(ch.encode("utf-8"))
                chars.append(ch)
                mapping.append((start + byte_off * 3, start + (byte_off + size) * 3))
                byte_off += size
            continue
        chars.append(text[index])
        mapping.append((index, index + 1))
        index += 1
    return "".join(chars), mapping


def _compose_maps(outer, inner):
    if not outer:
        return []
    last = len(outer) - 1
    composed = []
    for start, end in inner:
        if end <= start:
            continue
        start_i = min(max(start, 0), last)
        end_i = min(max(end - 1, 0), last)
        composed.append((outer[start_i][0], outer[end_i][1]))
    return composed


def _literal_plus_space(decoded, mapping, source):
    """Turn only a source literal '+' into space. '%2B' stays '+'."""
    if "+" not in decoded:
        return None
    chars = []
    changed = False
    for index, ch in enumerate(decoded):
        start, end = mapping[index] if index < len(mapping) else (index, index + 1)
        if ch == "+" and end - start == 1 and 0 <= start < len(source) and source[start:end] == "+":
            chars.append(" ")
            changed = True
        else:
            chars.append(ch)
    if not changed:
        return None
    return "".join(chars), list(mapping)


def _decode_views(text):
    """Raw text plus every decode layer, each mapped back to the source.

    Nested percent-decoding stops at a fixed limit. A layer that is still
    changing at that limit is marked so redaction can fail closed. A literal
    '+' becomes space only as an extra view; '+' produced by '%2B' does not.
    """
    views = [(text, _identity_map(text))]
    current = text
    mapping = _identity_map(text)
    exhausted = False
    for _step in range(_DECODE_LIMIT):
        decoded, inner = _percent_decode_once(current)
        if decoded == current:
            break
        mapping = _compose_maps(mapping, inner) if mapping else inner
        current = decoded
        views.append((current, mapping))
    else:
        decoded, _inner = _percent_decode_once(current)
        exhausted = decoded != current
    extras = []
    if ("%" in text) or ("=" in text) or ("+" in text):
        for layer, layer_map in views:
            variant = _literal_plus_space(layer, layer_map, text)
            if variant is not None:
                extras.append(variant)
    views.extend(extras)
    return views, exhausted


def _decode_map(text):
    return _percent_decode_once(text)


def _apply_spans(text, spans):
    merged = []
    for start, end in sorted(spans):
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    pieces = []
    cursor = 0
    for start, end in merged:
        start = max(start, cursor)
        pieces.append(text[cursor:start])
        pieces.append("<redacted>")
        cursor = max(end, cursor)
    pieces.append(text[cursor:])
    return "".join(pieces)


def _secret_spans(text, secrets_list, *, join=None):
    spans = []
    chosen = [secret for secret in secrets_list if secret]
    if not chosen:
        return spans
    forms = []
    seen = set()
    for secret in chosen:
        for form in _edge_forms(secret):
            if form not in seen:
                seen.add(form)
                forms.append(form)
    views, exhausted = _decode_views(text)
    if exhausted and join is None:
        return [(0, len(text))] if text else spans
    for decoded, mapping in views:
        if not decoded or not mapping:
            continue
        limit = len(mapping)
        for form in forms:
            start = 0
            while True:
                found = decoded.find(form, start)
                if found < 0 or found >= limit:
                    break
                end = found + len(form)
                if end > limit:
                    break
                span = mapping[found][0], mapping[end - 1][1]
                if join is None:
                    spans.append(span)
                elif span[0] < join < span[1]:
                    return [span]
                # Overlapping matches can cross a boundary after an earlier hit.
                start = found + 1
    return spans


def _hex_fold(encoded, case):
    pieces = []
    index = 0
    while index < len(encoded):
        if (
            encoded[index] == "%"
            and index + 2 < len(encoded)
            and encoded[index + 1] in _HEX
            and encoded[index + 2] in _HEX
        ):
            digits = encoded[index + 1:index + 3]
            digits = digits.lower() if case == "lower" else digits.upper()
            pieces.append("%" + digits)
            index += 3
            continue
        pieces.append(encoded[index])
        index += 1
    return "".join(pieces)


def _percent_encode_all(value, lower=False):
    pieces = []
    for char in value:
        for byte in char.encode("utf-8"):
            pieces.append("%" + format(byte, "02x" if lower else "02X"))
    return "".join(pieces)


_REPRESENTATION_CACHE = {}
_REPRESENTATION_CACHE_LIMIT = 512


def _build_representations(secret):
    from urllib.parse import quote_plus

    reps = []
    seen = set()

    def add(value):
        if isinstance(value, str) and value and value not in seen:
            seen.add(value)
            reps.append(value)

    def add_folded(value):
        add(value)
        add(_hex_fold(value, "lower"))
        add(_hex_fold(value, "upper"))

    add(secret)
    current = secret
    for _step in range(_DECODE_LIMIT):
        nxt, _mapping = _percent_decode_once(current)
        if nxt == current:
            break
        add(nxt)
        current = nxt
    # Every encoder the installer, the browser and a proxy may apply, and every
    # pair of them: quote(quote_plus(secret)) and its siblings are real leak
    # shapes when a secret contains a space or a plus sign.
    encoders = (
        lambda value: quote(value, safe=""),
        lambda value: quote(value),
        lambda value: quote_plus(value),
        lambda value: quote(value, safe=_URI_COMPONENT_SAFE),
        lambda value: _percent_encode_all(value),
    )
    first = [encode(secret) for encode in encoders]
    for value in first:
        add_folded(value)
    for outer in first:
        for encode in encoders:
            add_folded(encode(outer))
    layer = secret
    for _depth in range(_ENCODE_DEPTH):
        layer = _percent_encode_all(layer)
        add(layer)
        add(_hex_fold(layer, "lower"))
        add(quote(layer, safe=""))
    if " " in secret:
        plus = secret.replace(" ", "+")
        add(plus)
        add(quote(plus, safe=""))
    if "+" in secret:
        add(secret.replace("+", "%2B"))
        add(secret.replace("+", " "))
    return reps


def _representations(secret):
    """Every raw, decoded and encoded spelling of one secret."""
    if not isinstance(secret, str) or not secret:
        return []
    cached = _REPRESENTATION_CACHE.get(secret)
    if cached is None:
        cached = tuple(_build_representations(secret))
        if len(_REPRESENTATION_CACHE) >= _REPRESENTATION_CACHE_LIMIT:
            _REPRESENTATION_CACHE.clear()
        _REPRESENTATION_CACHE[secret] = cached
    return list(cached)


def _suffix_prefix_size(decoded, form, cap):
    """Largest `size` <= cap with `decoded` ending in `form[:size]`.

    Only positions where the last decoded character occurs in `form` are
    candidates, which keeps the overlap check linear for long encoded forms.
    """
    if not decoded or not form or cap <= 0:
        return 0
    cap = min(cap, len(decoded), len(form))
    last = decoded[-1]
    size = form.rfind(last, 0, cap) + 1
    while size > 0:
        if decoded.endswith(form[:size]):
            return size
        size = form.rfind(last, 0, size - 1) + 1
    return 0


def _prefix_suffix_size(decoded, form, cap):
    """Largest `size` <= cap with `decoded` starting in `form[-size:]`."""
    if not decoded or not form or cap <= 0:
        return 0
    cap = min(cap, len(decoded), len(form))
    index = form.find(decoded[0], max(0, len(form) - cap))
    while index >= 0:
        if decoded.startswith(form[index:]):
            return len(form) - index
        index = form.find(decoded[0], index + 1)
    return 0


def _incomplete_percent_start(text):
    end = len(text)
    if text.endswith("%"):
        end -= 1
    elif end >= 2 and text[-2] == "%" and text[-1] in _HEX:
        end -= 2
    # At most three complete octets can precede the missing UTF-8 byte.
    pos = end
    while pos >= 3 and end - pos < 9 and text[pos - 3] == "%" and all(
        ch in _HEX for ch in text[pos - 2:pos]
    ):
        pos -= 3
        byte = int(text[pos + 1:pos + 3], 16)
        if 0x80 <= byte <= 0xBF:
            continue
        if 0xC2 <= byte <= 0xF4:
            try:
                bytes.fromhex(text[pos:end].replace("%", "")).decode("utf-8")
            except UnicodeDecodeError as exc:
                if exc.reason == "unexpected end of data":
                    return pos
        break
    return end if end < len(text) else None


def _map_index(mapping, index, text_len):
    if not mapping:
        return max(0, min(index, text_len))
    if index <= 0:
        return mapping[0][0]
    if index >= len(mapping):
        return mapping[-1][1]
    return mapping[index][0]


def _edge_forms(secret):
    forms = []
    seen = set()
    for form in [secret] + _representations(secret):
        if form and form not in seen:
            seen.add(form)
            forms.append(form)
    return forms


def _decoded_edge_spans(text, secrets_list):
    """Mask a decoded prefix or suffix that could rebuild a secret across records."""
    spans = []
    chosen = [secret for secret in secrets_list if secret]
    if not text or not chosen:
        return spans
    views, exhausted = _decode_views(text)
    if exhausted:
        return [(0, len(text))]
    for decoded, mapping in views:
        if not decoded or not mapping:
            continue
        incomplete = _incomplete_percent_start(decoded)
        if incomplete is not None:
            spans.append((_map_index(mapping, incomplete, len(text)), mapping[-1][1]))
        # An unterminated escape must not hide the secret prefix in front of it.
        probe = decoded if incomplete is None else decoded[:incomplete]
        if not probe:
            continue
        for secret in chosen:
            for form in _edge_forms(secret):
                size = _suffix_prefix_size(probe, form, min(len(form) - 1, len(probe)))
                if size:
                    spans.append((mapping[len(probe) - size][0], mapping[-1][1]))
                size = _prefix_suffix_size(decoded, form, min(len(form) - 1, len(decoded)))
                if size:
                    spans.append((mapping[0][0], mapping[size - 1][1]))
                if probe != form and probe in form:
                    spans.append((0, len(text)))
    return spans


def _tail_hold_start(text, secrets_list):
    """Return the first index that must stay buffered.

    A suffix is held when any decode layer ends with an incomplete percent
    escape, or when a decoded suffix is a prefix of a registered secret or of
    one of its encoded forms. The held span is mapped back to the source. An
    incomplete escape is removed before the prefix comparison so the secret
    text in front of it is still held, and the earlier of the two positions
    wins.
    """
    if not text:
        return 0
    start = len(text)
    views, exhausted = _decode_views(text)
    if exhausted and secrets_list:
        return 0
    for decoded, mapping in views:
        if not decoded or not mapping:
            continue
        incomplete = _incomplete_percent_start(decoded)
        if incomplete is not None:
            start = min(start, _map_index(mapping, incomplete, len(text)))
        probe = decoded if incomplete is None else decoded[:incomplete]
        if not probe:
            continue
        for secret in secrets_list:
            if not secret:
                continue
            for form in _edge_forms(secret):
                size = _suffix_prefix_size(probe, form, min(len(form) - 1, len(probe)))
                if size:
                    start = min(start, mapping[len(probe) - size][0])
    return start


_KEY_VALUE = re.compile(
    r"(?i)(\b(?:password|passwd|secret|token|api_key|access_key|bearer)\b\s*[:=]\s*)([^\s&]+)"
)
_KEY_PREFIX = re.compile(
    r"(?i)\b(?:password|passwd|secret|token|api_key|access_key|bearer)\b\s*[:=]\s*$"
)
_KEY_VALUE_OPEN = re.compile(
    r"(?i)\b(?:password|passwd|secret|token|api_key|access_key|bearer)\b\s*[:=]\s*[^\s&]*$"
)
_URI_SCHEME = re.compile(r"postgres(?:ql)?://\S+", re.IGNORECASE)
_URI_OPEN = re.compile(r"postgres(?:ql)?://\S*$", re.IGNORECASE)
_URL_CREDS = re.compile(r"(https?://[^:\s/@]+:)([^@\s]+)(@)", re.IGNORECASE)
_URL_AUTHORITY = re.compile(r"https?://[^:\s/@]*\Z", re.IGNORECASE)
_URL_OPEN = re.compile(r"https?://[^:\s/@]+:", re.IGNORECASE)
_URL_OPEN_TAIL = re.compile(r"(https?://[^:\s/@]+:)([^\s@]+)$", re.IGNORECASE)

# A discarded span resumes at the first character that cannot belong to it.
_DROP_TERMINATORS = {
    "authority": lambda char: char in "/@" or char.isspace(),
    "userinfo": lambda char: char == "@" or char.isspace(),
    "assignment": lambda char: char == "&" or char.isspace(),
    "uri": lambda char: char.isspace(),
    # A registered secret cannot be proven finished once its head was dropped:
    # nothing resumes, the rest of the stream is refused instead of leaked.
    "secret": lambda char: False,
}


def _redact_open_userinfo(text):
    return _URL_OPEN_TAIL.sub(lambda match: match.group(1) + "<redacted>", text)


def _open_userinfo_at(text):
    """Return the match of an unterminated `scheme://user:` prefix, if any."""
    found = None
    for match in _URL_OPEN.finditer(text):
        rest = text[match.end():]
        if "@" not in rest and not re.search(r"\s", rest):
            found = match
    return found


def _open_span_mode(text):
    """Name the sensitive span that is still open at the end of `text`."""
    if not text:
        return None
    if _open_userinfo_at(text) is not None:
        return "userinfo"
    if _URI_OPEN.search(text):
        return "uri"
    if _KEY_VALUE_OPEN.search(text):
        return "assignment"
    return None


def contains_secret(text, secrets=None):
    """True when `text` holds a whole secret or one of its encoded spellings."""
    if not isinstance(text, str) or not text:
        return False
    chosen = list(runtime_secrets() if secrets is None else secrets)
    for secret in chosen:
        if not secret:
            continue
        for form in _edge_forms(secret):
            if form and form in text:
                return True
    return False


_TERMINAL_ESCAPE_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b\n]*(?:\x07|\x1b\\)"
    r"|\x1b[PX^_][^\x1b\n]*(?:\x07|\x1b\\)"
    r"|\x1b[PX^_]"
    r"|\x1b[ -/]+[0-~]"
    r"|\x1b[0-9:;<=>?@-OQ-WYZ\\`a-z{-~]"
    r"|\x9b[0-?]*[ -/]*[@-~]"
    r"|[\x80-\x9f]"
)
_INCOMPLETE_TERMINAL = re.compile(
    r"(?:\x1b[ -/]*|(?:\x1b\[|\x9b)[0-?]*[ -/]*|\x1b\][^\x07\x1b\n]*\x1b?|\x1b[PX^_][^\x1b\n]*\x1b?)\Z"
)


def strip_terminal_escapes(text):
    """Strip terminal controls before matching secrets, including split literals."""
    return _TERMINAL_ESCAPE_RE.sub("", text).replace("\x1b", "")


def redact_text(text, secrets=None):
    if not isinstance(text, str):
        return text
    text = strip_terminal_escapes(text)
    chosen = list(runtime_secrets() if secrets is None else secrets)
    views, exhausted = _decode_views(text)
    if exhausted and chosen:
        return "<redacted>"
    redacted = _apply_spans(text, _secret_spans(text, chosen)) if chosen else text
    redacted = _KEY_VALUE.sub(lambda match: match.group(1) + "<redacted>", redacted)
    redacted = _URL_CREDS.sub(lambda match: match.group(1) + "<redacted>" + match.group(3), redacted)
    redacted = _redact_open_userinfo(redacted)
    return _URI_SCHEME.sub("<redacted>", redacted)


class StreamingRedactor:
    """Redact before a chunk is emitted. A short tail is held so a secret split
    by a chunk boundary, a carriage return, or a percent-encoded byte cannot leak.
    Unterminated URL userinfo stays held until '@' or the end of the stream.
    Oversized open userinfo, open key/value assignments and open PostgreSQL URIs
    are discarded until their terminator, so trimming the buffer can never turn
    a still-open sensitive span into plain text.
    """

    def __init__(self, secrets=()):
        self.secrets = []
        self.buf = ""
        self._escape_tail = ""
        self._drop_mode = None
        for secret in list(secrets) + list(runtime_secrets()):
            self.add(secret)

    def add(self, secret):
        register_runtime_secret(secret)
        if isinstance(secret, str) and secret and secret not in self.secrets:
            self.secrets.append(secret)

    def _hold(self):
        longest = 16
        for secret in self.secrets:
            longest = max(longest, len(secret) + 8)
            for rep in _representations(secret):
                longest = max(longest, min(len(rep), 240))
        return longest

    def _buffer_cap(self):
        return max(4096, self._hold() + 64)

    def _userinfo_limit(self):
        return 1024

    def push(self, chunk, final=False):
        if not isinstance(chunk, str):
            chunk = str(chunk)
        chunk = self._escape_tail + chunk
        self._escape_tail = ""
        if not final:
            partial = _INCOMPLETE_TERMINAL.search(chunk)
            if partial:
                self._escape_tail = chunk[partial.start():]
                chunk = chunk[:partial.start()]
                if len(self._escape_tail) > self._buffer_cap():
                    self._escape_tail = ""
                    self.buf = ""
                    self._drop_mode = "secret"
                    return "<redacted>"
        chunk = strip_terminal_escapes(chunk)
        if self._drop_mode is not None:
            stop = _DROP_TERMINATORS[self._drop_mode]
            cut = None
            for index, char in enumerate(chunk):
                if self._drop_mode == "authority" and char == ":":
                    self._drop_mode = "userinfo"
                    stop = _DROP_TERMINATORS["userinfo"]
                if stop(char):
                    cut = index
                    break
            if cut is None:
                if final:
                    self._drop_mode = None
                return ""
            self._drop_mode = None
            chunk = chunk[cut:]
        self.buf += chunk
        if final:
            out = redact_text(self.buf, self.secrets)
            self.buf = ""
            return out
        overflow = self._bound_open_userinfo()
        if overflow is not None:
            return overflow
        cut = len(self.buf) - 16
        cut = min(cut, _tail_hold_start(self.buf, self.secrets))
        open_at = self._open_userinfo_start(self.buf)
        if open_at is not None:
            cut = min(cut, open_at)
        if cut <= 0:
            return self._cap_buffer()
        cut = self._safe_cut(cut)
        if cut <= 0:
            return self._cap_buffer()
        head, self.buf = self.buf[:cut], self.buf[cut:]
        return redact_text(head, self.secrets)

    def _cap_buffer(self):
        """Trim an oversized buffer without turning an open span into plain text."""
        if len(self.buf) <= self._buffer_cap():
            return ""
        keep = min(len(self.buf), max(16, self._hold()))
        drop_from = len(self.buf) - keep
        crossing = [start for start, end in _secret_spans(self.buf, self.secrets)
                    if start < drop_from < end]
        if crossing:
            drop_from = min(crossing)
        if drop_from <= 0 or len(self.buf) - drop_from > 4 * self._buffer_cap():
            self.buf = ""
            self._drop_mode = "secret"
            return "<redacted>"
        head = self.buf[:drop_from]
        tail = self.buf[drop_from:]
        mode = _open_span_mode(head)
        if mode is None:
            self.buf = tail
            return "<redacted>"
        # The dropped head ends inside a sensitive span: keep discarding through
        # the retained tail until that span's terminator.
        self.buf = ""
        self._drop_mode = mode
        stop = _DROP_TERMINATORS[mode]
        for index, char in enumerate(tail):
            if stop(char):
                self._drop_mode = None
                self.buf = tail[index:]
                break
        return "<redacted>"

    def _bound_open_userinfo(self):
        open_at = self._open_userinfo_start(self.buf)
        if open_at is None:
            return None
        # Before the colon, a long hostname may still be a username.
        if len(self.buf) - open_at > self._buffer_cap() and _URL_AUTHORITY.match(self.buf, open_at):
            head, self.buf = self.buf[:open_at], ""
            self._drop_mode = "authority"
            return redact_text(head, self.secrets) + "<redacted>"
        match = None
        for found in _URL_OPEN.finditer(self.buf):
            if found.start() == open_at:
                match = found
                break
        if match is None:
            return None
        userinfo = self.buf[match.end():]
        if match.end() - open_at > self._buffer_cap():
            head, self.buf = self.buf[:open_at], ""
            self._drop_mode = "userinfo"
            return redact_text(head, self.secrets) + "<redacted>"
        if len(userinfo) <= self._userinfo_limit():
            return None
        head = self.buf[:match.end()]
        self.buf = ""
        self._drop_mode = "userinfo"
        return redact_text(head, self.secrets) + "<redacted>"

    def _open_userinfo_start(self, text):
        found = _open_userinfo_at(text) or _URL_AUTHORITY.search(text)
        return None if found is None else found.start()

    def _safe_cut(self, cut):
        window = self.buf
        earliest = cut
        for start, end in _secret_spans(window, self.secrets):
            if start < cut < end:
                earliest = min(earliest, start)
        for pattern in (_KEY_VALUE, _URL_CREDS, _URI_SCHEME):
            for match in pattern.finditer(window):
                if match.start() < cut < match.end():
                    earliest = min(earliest, match.start())
        open_at = self._open_userinfo_start(window)
        if open_at is not None and open_at < earliest:
            earliest = open_at
        prefix_match = _KEY_PREFIX.search(window[:earliest])
        if prefix_match:
            earliest = min(earliest, prefix_match.start())
        hold_at = _tail_hold_start(window, self.secrets)
        if hold_at < earliest:
            earliest = hold_at
        if earliest >= 1 and window[earliest - 1] == "%":
            earliest -= 1
        elif earliest >= 2 and window[earliest - 2] == "%" and window[earliest - 1] in _HEX:
            earliest -= 2
        return earliest

    def _edge_spans(self, text):
        spans = _decoded_edge_spans(text, self.secrets)
        for secret in self.secrets:
            for rep in _representations(secret):
                if len(rep) < 2 or not text:
                    continue
                size = _suffix_prefix_size(text, rep, min(len(rep) - 1, len(text)))
                if size:
                    spans.append((len(text) - size, len(text)))
                size = _prefix_suffix_size(text, rep, min(len(rep) - 1, len(text)))
                if size:
                    spans.append((0, size))
        return spans

    def seal(self, chunk):
        """Redact one complete field and mask partial secret edges.

        Edges are checked on the raw text and on every decode view, including
        quote(), quote_plus(), and encodeURIComponent forms, so separately
        sealed records cannot be joined back into the value.
        """
        text = redact_text("" if chunk is None else str(chunk), self.secrets)
        spans = self._edge_spans(text)
        if text:
            for secret in self.secrets:
                for rep in _representations(secret):
                    if text != rep and text in rep:
                        spans.append((0, len(text)))
                        break
        if spans:
            text = _apply_spans(text, spans)
        if not text.strip():
            return "<redacted>"
        return text

    def masks_join(self, previous, current):
        """True when previous tail plus current text rebuilds a secret."""
        if not previous or current is None:
            return False
        previous = str(previous)
        return bool(_secret_spans(previous + str(current), self.secrets, join=len(previous)))


if __name__ == '__main__':
    if not __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from deploy_local.py.secrets_mgr import main as _pkg_main
        sys.exit(_pkg_main(sys.argv[1:]))
    sys.exit(main(sys.argv[1:]))
