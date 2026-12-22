"""Project scope, pre-manifest labels, bind ownership, and the Orb DNS probe."""

from __future__ import annotations

import copy
import errno
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import stat
import struct
import subprocess
import sys
import tempfile
import unicodedata
from urllib.parse import urlsplit, urlunsplit
import uuid

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from deploy_local.py import options_schema as schema

ConfigError = schema.ConfigError
ROOT_COMPOSE_NAMES = (
    "linux-megaui-compose.yml",
    "linux-storage-only-compose.yml",
    "macos-orbstack-megaui-compose.yml",
    "macos-orbstack-storage-only-compose.yml",
)
SERVICE_ORDER = (
    "postgres",
    "redis",
    "rustfs",
    "rustfs-init",
    "mega2",
    "website-db-init",
    "megaui-collab",
    "megaui-next",
    "nginx",
)
SERVICES = {
    "storage-only": ("postgres", "redis", "rustfs", "rustfs-init", "mega2"),
    "megaui": (
        "postgres",
        "redis",
        "rustfs",
        "rustfs-init",
        "mega2",
        "website-db-init",
        "megaui-collab",
        "megaui-next",
    ),
}
VOLUMES = ("mega2-postgres", "mega2-redis", "mega2-rustfs", "mega2-data")
DEFAULT_PROBE_IMAGE = "redis:8.10.1-alpine3.23"
MAX_DESCENDANT_DIRS = 16384
MAX_EVIDENCE_BYTES = 8 * 1024 * 1024
MAX_RETAINED_IDENTITY_BINDS = 256
_ATOMIC_TMP_PREFIX = ".m2t."
_ATOMIC_TMP_SAMPLE = _ATOMIC_TMP_PREFIX + ("x" * 12)


def _validate_safe_text(value, key=None, message="expected a non-empty string"):
    if not isinstance(value, str):
        raise ConfigError("INVALID_VALUE", message, key=key)
    schema._reject_control(key, value)
    schema._validate_utf8_string(key, value)
    if value == "":
        raise ConfigError("INVALID_VALUE", message, key=key)
    return value


def _normalize_dir(raw, cwd, home=None, key="deployment.deploy_dir"):
    if not isinstance(raw, str):
        raise ConfigError("INVALID_VALUE", "expected a non-empty deployment directory", key=key)
    schema._reject_control(key, raw)
    schema._validate_utf8_string(key, raw)
    if raw == "":
        raise ConfigError("INVALID_VALUE", "expected a non-empty deployment directory", key=key)
    text = raw
    if text == "~" or text.startswith("~/"):
        eff_home = home if home is not None else os.environ.get("HOME")
        if not eff_home:
            raise ConfigError(
                "DEPLOY_DIR_UNRESOLVED",
                "HOME is unset. Set MEGA2_DEPLOY_DIR.",
                key=key,
            )
        schema._reject_control(key, eff_home)
        schema._validate_utf8_string(key, eff_home)
        text = schema._expand_user_path(text, environ={"HOME": eff_home})
    while len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    if not text.startswith("/"):
        base_cwd = cwd if cwd else os.getcwd()
        if not os.path.isabs(base_cwd):
            base_cwd = schema._safe_abspath(base_cwd, key=key)
        text = os.path.join(base_cwd, text)
    try:
        normalized = os.path.normpath(text)
    except OSError:
        raise ConfigError(
            "INVALID_VALUE",
            "Cannot normalize deployment directory path.",
            key=key,
        ) from None
    schema._reject_control(key, normalized)
    schema._validate_utf8_string(key, normalized)
    if normalized in ("/", "//"):
        raise ConfigError("INVALID_VALUE", "the filesystem root is not accepted", key=key)
    return normalized


def resolve_deploy_dir(
    *,
    cli=None,
    environ=None,
    configured=None,
    state_dir=None,
    cwd=".",
    home=None,
):
    """Return (path, source) without creating any directory."""
    environ = dict(environ or {})
    if home is None:
        home = environ.get("HOME")
    if cli:
        raw, source = cli, "cli"
    elif environ.get("MEGA2_DEPLOY_DIR"):
        raw, source = environ["MEGA2_DEPLOY_DIR"], "env"
    elif configured:
        raw, source = configured, "config"
    elif state_dir:
        raw, source = state_dir, "resolved"
    else:
        if not home:
            raise ConfigError(
                "DEPLOY_DIR_UNRESOLVED",
                "HOME is unset. Set MEGA2_DEPLOY_DIR.",
                key="deployment.deploy_dir",
            )
        schema._reject_control("deployment.deploy_dir", home)
        schema._validate_utf8_string("deployment.deploy_dir", home)
        raw, source = os.path.join(home, ".mega2"), "default"
    return _normalize_dir(raw, cwd, home=home, key="deployment.deploy_dir"), source


def _resolve_project_with_source(*, cli_project=None, configured_project=None, saved_project=None):
    """Choose -p/cli, configured, saved deploy-state.json, then mega2."""
    if cli_project:
        chosen, source = cli_project, "cli"
    elif configured_project:
        chosen, source = configured_project, "config"
    elif saved_project:
        chosen, source = saved_project, "saved"
    else:
        chosen, source = schema.DEFAULT_PROJECT, "default"
    if not isinstance(chosen, str):
        raise ConfigError(
            "INVALID_VALUE",
            "expected a safe logical project name",
            key="deployment.project_name",
        )
    schema._reject_control("deployment.project_name", chosen)
    schema._validate_utf8_string("deployment.project_name", chosen)
    if not schema.PROJECT_RE.fullmatch(chosen):
        raise ConfigError(
            "INVALID_VALUE",
            "expected a safe logical project name",
            key="deployment.project_name",
        )
    return chosen, source


def resolve_project_name(*, cli_project=None, configured_project=None, saved_project=None):
    """Return validated logical project name (ignoring Compose YAML name)."""
    chosen, _source = _resolve_project_with_source(
        cli_project=cli_project,
        configured_project=configured_project,
        saved_project=saved_project,
    )
    return chosen


def resolve_scope(
    *,
    cli_project=None,
    configured_project=None,
    cli_dir=None,
    environ=None,
    configured_dir=None,
    state_dir=None,
    cwd=".",
    home=None,
    compose_yaml_name=None,
):
    """Resolve deploy dir and logical project (allowing symlinked deploy_dir when state is absent)."""
    del compose_yaml_name
    env_map = dict(environ or {})
    if home is not None and "HOME" not in env_map:
        env_map["HOME"] = home
    deploy_dir, source = resolve_deploy_dir(
        cli=cli_dir,
        environ=environ,
        configured=configured_dir,
        state_dir=state_dir,
        cwd=cwd,
        home=home,
    )
    state_file = Path(deploy_dir) / "deploy-state.json"
    try:
        os.lstat(state_file)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            saved_values = {}
        else:
            raise ConfigError("UNSAFE_PATH", "Refusing to read state through an unsafe path.") from exc
    else:
        saved_values = schema.read_saved_values(state_file, environ=env_map)
    saved_project = saved_values.get("deployment.project_name") or None
    project, project_source = _resolve_project_with_source(
        cli_project=cli_project,
        configured_project=configured_project,
        saved_project=saved_project,
    )
    authority = os.path.join(deploy_dir, "secrets", project)
    return {
        "deploy_dir": deploy_dir,
        "project": project,
        "authority_root": authority,
        "source": source,
        "project_source": project_source,
    }


def open_resolved_scope(resolved, opener):
    """Open only the already resolved authority path."""
    resolve_project_name(cli_project=resolved.get("project"))
    authority = _validate_safe_text(
        resolved.get("authority_root"),
        key="deployment.deploy_dir",
        message="expected a valid authority root",
    )
    opener(authority)
    return authority


def rustfs_container_name(project):
    """Return the external RustFS container name for the given logical project."""
    clean = resolve_project_name(cli_project=project)
    return schema.rustfs_container_name(clean)


_MACOS_S3_MANAGED_ENV = (
    ("mega2", "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"),
    ("mega2", "MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"),
    ("megaui-next", "S3_ENDPOINT"),
    ("megaui-next", "S3_PUBLIC_URL"),
)


def _env_as_dict(raw_env):
    out = {}
    if isinstance(raw_env, dict):
        for k, v in raw_env.items():
            if v is not None:
                out[str(k)] = str(v)
    elif isinstance(raw_env, list):
        for item in raw_env:
            if isinstance(item, str) and "=" in item:
                k, _, v = item.partition("=")
                out[k] = v
    return out


def _canonical_orb_host(host):
    low = (host or "").strip().lower()
    if low.endswith(".") and not low.endswith(".."):
        return low[:-1]
    return low


def _is_orb_rustfs_hostname(host):
    canon = _canonical_orb_host(host)
    if not canon:
        return False
    return canon == "mega2-rustfs.orb.local" or canon.endswith("-rustfs.orb.local")


def _custom_orb_container(config):
    """Return a non-default RustFS container_name set in user Compose input, else None."""
    body = ((config or {}).get("services") or {}).get("rustfs")
    if not isinstance(body, dict):
        return None
    name = str(body.get("container_name") or "").strip()
    if name and name != "mega2-rustfs":
        return name
    return None


def _is_macos_orb_config(config, platform=None):
    if platform is not None:
        if platform not in ("macos", "linux"):
            raise ConfigError("INVALID_VALUE", "expected macos or linux", key="deployment.platform")
        return platform == "macos"
    services = (config or {}).get("services") or {}
    if not isinstance(services, dict):
        return False
    rustfs_body = services.get("rustfs") or {}
    if isinstance(rustfs_body, dict):
        cname = str(rustfs_body.get("container_name") or "").strip()
        if cname == "mega2-rustfs" or cname.endswith("-rustfs"):
            return True
    for svc_name, env_key in _MACOS_S3_MANAGED_ENV:
        svc_body = services.get(svc_name)
        if not isinstance(svc_body, dict):
            continue
        val = _env_as_dict(svc_body.get("environment")).get(env_key, "")
        if not val or "orb.local" not in val.lower():
            continue
        try:
            parsed = urlsplit(val)
        except ValueError:
            continue
        if (parsed.scheme or "").lower() in ("http", "https") and _is_orb_rustfs_hostname(parsed.hostname):
            return True
    return False


def _canonicalize_custom_orb_url(value, custom):
    """Strip canonical trailing DNS dot on custom default RustFS .orb.local URLs without altering ports."""
    if not isinstance(value, str) or "orb.local" not in value.lower() or not custom:
        return value
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return value
    if parsed.username is not None or parsed.password is not None:
        return value
    raw_host = (parsed.hostname or "").lower()
    canon_host = _canonical_orb_host(raw_host)
    custom_host = f"{custom.lower()}.orb.local"
    if canon_host not in (custom_host, "mega2-rustfs.orb.local"):
        return value
    try:
        cur_port = parsed.port
    except ValueError:
        return value
    if raw_host == canon_host and parsed.scheme == scheme:
        return value
    netloc = f"{canon_host}:{cur_port}" if cur_port is not None else canon_host
    return urlunsplit((scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def rewrite_macos_orb_url(value, project, custom=None):
    """Rewrite managed/custom RustFS .orb.local S3 URLs to http://{project}-rustfs.orb.local:9000."""
    if not isinstance(value, str) or "orb.local" not in value.lower():
        return value
    target_container = schema.validate_macos_orb_project(resolve_project_name(cli_project=project))
    target_host = f"{target_container}.orb.local"
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return value
    if parsed.username is not None or parsed.password is not None:
        return value
    raw_host = (parsed.hostname or "").lower()
    canon_host = _canonical_orb_host(raw_host)
    match_hosts = {"mega2-rustfs.orb.local", target_host}
    if custom:
        match_hosts.add(f"{custom.lower()}.orb.local")
    if canon_host not in match_hosts:
        return value
    try:
        cur_port = parsed.port
    except ValueError:
        cur_port = None
    if parsed.scheme == "http" and raw_host == target_host and cur_port == schema.MACOS_RUSTFS_INTERNAL_PORT:
        return value
    return urlunsplit(
        (
            "http",
            f"{target_host}:{schema.MACOS_RUSTFS_INTERNAL_PORT}",
            parsed.path,
            parsed.query,
            parsed.fragment,
        )
    )


def apply_macos_orb_isolation(model, config, project, *, platform=None):
    """Apply project-scoped rustfs container_name and managed S3 .orb.local:9000 routing on macOS OrbStack."""
    clean_project = resolve_project_name(cli_project=project)
    if not _is_macos_orb_config(config, platform=platform):
        return model
    target_container = schema.validate_macos_orb_project(clean_project)
    raw_services = (config or {}).get("services") or {}
    custom = _custom_orb_container(config)
    user_named = bool(custom and clean_project == schema.DEFAULT_PROJECT)
    if "rustfs" in raw_services:
        model["_orb_project"] = clean_project
        model["services"].setdefault("rustfs", {})["container_name"] = custom if user_named else target_container
    for svc_name, env_key in _MACOS_S3_MANAGED_ENV:
        svc_body = raw_services.get(svc_name)
        if not isinstance(svc_body, dict):
            continue
        env_map = _env_as_dict(svc_body.get("environment"))
        if env_key not in env_map:
            continue
        env_val = env_map[env_key]
        if user_named:
            rewritten = _canonicalize_custom_orb_url(env_val, custom)
        else:
            rewritten = rewrite_macos_orb_url(env_val, clean_project, custom=custom)
        if rewritten != env_val:
            model["services"].setdefault(svc_name, {}).setdefault("environment", {})[env_key] = rewritten
    return model


def _canonical_authority_str(authority_root):
    clean = _validate_safe_text(
        authority_root,
        key="deployment.deploy_dir",
        message="expected a valid authority root",
    )
    _, auth_phys, _, _ = _validate_authority_root(clean)
    return str(auth_phys)


def scope_labels(project, authority_root):
    """Return pre-manifest informational scope labels without authority_schema or deployment_id."""
    clean_project = resolve_project_name(cli_project=project)
    clean_root = _canonical_authority_str(authority_root)
    return {
        "com.mega2.project": clean_project,
        "com.mega2.authority_root": clean_root,
    }


def _is_forbidden_label(key):
    return (
        key in schema.FORBIDDEN_LABELS
        or "deployment_id" in key
        or "authority_schema" in key
    )


def _extract_label_keys(raw_labels):
    keys = []
    if isinstance(raw_labels, dict):
        keys.extend(str(k) for k in raw_labels)
    elif isinstance(raw_labels, list):
        for item in raw_labels:
            if isinstance(item, str):
                keys.append(item.partition("=")[0])
    return keys


def _labels_as_dict(raw_labels):
    out = {}
    if isinstance(raw_labels, dict):
        for k, v in raw_labels.items():
            out[str(k)] = "" if v is None else str(v)
    elif isinstance(raw_labels, list):
        for item in raw_labels:
            if isinstance(item, str):
                k, sep, v = item.partition("=")
                out[k] = v if sep else ""
    return out


def stamp_labels(model, project, authority_root):
    """Stamp pre-manifest scope labels on services, networks, and named volumes."""
    labels = scope_labels(project, authority_root)
    for collection in (model["services"], model["networks"], model["volumes"]):
        for resource in collection.values():
            current = resource.setdefault("labels", {})
            for existing_key in [k for k in current if _is_forbidden_label(k)]:
                current.pop(existing_key, None)
            current.update(labels)
    return model


def count_label_gaps(model, allow_empty_volumes=False, expected_project=None, expected_authority_root=None):
    """Count missing/mismatched scope labels, forbidden pre-manifest labels, or empty collections."""
    gaps = 0
    if not model.get("services") or not model.get("networks"):
        gaps += 1
    if not allow_empty_volumes and not model.get("volumes"):
        gaps += 1
    for collection in (
        model.get("services") or {},
        model.get("networks") or {},
        model.get("volumes") or {},
    ):
        for resource in collection.values():
            labels = _labels_as_dict(resource.get("labels"))
            for key in schema.SCOPE_LABELS:
                val = labels.get(key)
                if not val:
                    gaps += 1
                elif key == "com.mega2.project" and expected_project is not None and val != expected_project:
                    gaps += 1
                elif key == "com.mega2.authority_root" and expected_authority_root is not None and val != expected_authority_root:
                    gaps += 1
            for key in labels:
                if _is_forbidden_label(key):
                    gaps += 1
    return gaps


def verify_rendered_config(
    config,
    project,
    authority_root,
    allow_empty_volumes=None,
    compose_escaped=True,
    platform=None,
    orb_project=None,
    source=None,
):
    """Verify merged `docker compose config --format json` output carries exact scope labels and Orb isolation."""
    clean_project = resolve_project_name(cli_project=project)
    clean_root = _canonical_authority_str(authority_root)
    if not isinstance(config, dict):
        raise ConfigError("INVALID_VALUE", "Rendered Compose configuration must be a JSON object.")
    services = config.get("services") or {}
    networks = config.get("networks") or {}
    volumes = config.get("volumes") or {}
    if allow_empty_volumes is None:
        allow_empty_volumes = len(volumes) == 0
    for col_name, col in (("services", services), ("networks", networks), ("volumes", volumes)):
        if not isinstance(col, dict):
            raise ConfigError("INVALID_VALUE", f"Compose {col_name} must be an object.")
        for res_name, res_body in col.items():
            labels = _labels_as_dict((res_body or {}).get("labels"))
            for key in labels:
                if _is_forbidden_label(key):
                    raise ConfigError(
                        "FORBIDDEN_PREMANIFEST_LABEL",
                        f"Forbidden pre-manifest label {key!r} present on {col_name}/{res_name}.",
                    )
    expected_root = clean_root.replace("$", "$$") if compose_escaped else clean_root
    gaps = count_label_gaps(
        {"services": services, "networks": networks, "volumes": volumes},
        allow_empty_volumes=allow_empty_volumes,
        expected_project=clean_project,
        expected_authority_root=expected_root,
    )
    if gaps != 0:
        raise ConfigError(
            "LABEL_GAP",
            "Rendered Compose configuration is missing or mismatched on pre-manifest scope labels.",
        )
    if _is_macos_orb_config(config, platform=platform):
        effective_orb = resolve_project_name(cli_project=orb_project or clean_project)
        expected_container = schema.validate_macos_orb_project(effective_orb)
        src_services = (source.get("services") or {}) if isinstance(source, dict) else {}
        custom_src = _custom_orb_container(source) if source is not None else _custom_orb_container(config)
        user_named = effective_orb == schema.DEFAULT_PROJECT and custom_src is not None
        mega2_body = services.get("mega2")
        mega2_env = _env_as_dict(mega2_body.get("environment")) if isinstance(mega2_body, dict) else {}
        src_mega2_body = src_services.get("mega2")
        src_mega2_env = _env_as_dict(src_mega2_body.get("environment")) if isinstance(src_mega2_body, dict) else {}
        rustfs_body = services.get("rustfs") if isinstance(services.get("rustfs"), dict) else None
        src_rustfs = src_services.get("rustfs") if isinstance(src_services.get("rustfs"), dict) else None
        _svc_source = src_services if source is not None else services
        _has_service_config = any(
            isinstance(body, dict) and bool(set(body.keys()) - {"image", "labels"})
            for body in _svc_source.values()
        )
        is_full_macos_stack = (
            bool(mega2_env)
            or bool(src_mega2_env)
            or (src_rustfs is not None and ("container_name" in src_rustfs or _has_service_config))
            or (rustfs_body is not None and ("container_name" in rustfs_body or _has_service_config))
        )
        want_container = custom_src if user_named else expected_container
        if source is not None and src_rustfs is not None and rustfs_body is None:
            raise ConfigError(
                "ORB_ISOLATION_MISMATCH",
                f"Service rustfs is missing from rendered macOS Compose configuration for project {clean_project!r}.",
                key="deployment.project_name",
            )
        if rustfs_body is not None and is_full_macos_stack:
            cname = str(rustfs_body.get("container_name") or "").strip()
            if not cname:
                raise ConfigError(
                    "ORB_ISOLATION_MISMATCH",
                    f"Missing rustfs container_name for macOS project {clean_project!r}.",
                    key="deployment.project_name",
                )
            if cname != want_container:
                raise ConfigError(
                    "ORB_ISOLATION_MISMATCH",
                    f"Expected rustfs container_name {want_container!r} for macOS project {clean_project!r}, got {cname!r}.",
                    key="deployment.project_name",
                )
            effective_container = want_container
        else:
            effective_container = want_container
        target_host = f"{effective_container.lower()}.orb.local"
        managed_orb_hosts = {target_host, "mega2-rustfs.orb.local"}
        if custom_src:
            managed_orb_hosts.add(f"{custom_src.lower()}.orb.local")

        if source is not None:
            for svc_name, env_key in _MACOS_S3_MANAGED_ENV:
                src_svc = src_services.get(svc_name)
                src_env = _env_as_dict(src_svc.get("environment")) if isinstance(src_svc, dict) else {}
                cur_svc = services.get(svc_name)
                cur_env = _env_as_dict(cur_svc.get("environment")) if isinstance(cur_svc, dict) else {}
                if env_key not in src_env:
                    if env_key in cur_env:
                        raise ConfigError(
                            "ORB_ISOLATION_MISMATCH",
                            f"Service {svc_name} env {env_key} was unexpectedly introduced during Compose merge: {cur_env[env_key]!r}.",
                            key="deployment.project_name",
                        )
                    continue
                src_val = src_env[env_key]
                if not src_val.strip():
                    if cur_env.get(env_key, "") != src_val:
                        raise ConfigError(
                            "ORB_ISOLATION_MISMATCH",
                            f"Service {svc_name} env {env_key} changed from blank to {cur_env.get(env_key, '')!r}.",
                            key="deployment.project_name",
                        )
                    continue
                if user_named:
                    expected_val = _canonicalize_custom_orb_url(src_val, custom_src)
                else:
                    expected_val = rewrite_macos_orb_url(src_val, effective_orb, custom=custom_src)
                actual_val = cur_env.get(env_key, "")
                if not actual_val.strip() or actual_val != expected_val:
                    raise ConfigError(
                        "ORB_ISOLATION_MISMATCH",
                        f"Service {svc_name} env {env_key} expected {expected_val!r}, got {actual_val!r}.",
                        key="deployment.project_name",
                    )
            src_init = src_services.get("rustfs-init")
            if isinstance(src_init, dict) and src_init.get("entrypoint") is not None:
                cur_init = services.get("rustfs-init")
                if not isinstance(cur_init, dict) or cur_init.get("entrypoint") != src_init.get("entrypoint"):
                    raise ConfigError(
                        "ORB_ISOLATION_MISMATCH",
                        "Service rustfs-init entrypoint changed unexpectedly during Compose merge.",
                        key="deployment.project_name",
                    )
        elif is_full_macos_stack:
            storage_type = mega2_env.get("STORAGE_TYPE", "").strip().lower()
            is_megaui = isinstance(services.get("megaui-next"), dict) or isinstance(services.get("megaui-collab"), dict)
            web_body = services.get("megaui-next")
            web_env = _env_as_dict(web_body.get("environment")) if isinstance(web_body, dict) else {}
            if storage_type not in ("local", "gcs"):
                if is_megaui:
                    required_envs = (
                        ("mega2", "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL", mega2_env),
                        ("mega2", "MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL", mega2_env),
                        ("megaui-next", "S3_ENDPOINT", web_env),
                        ("megaui-next", "S3_PUBLIC_URL", web_env),
                    )
                else:
                    required_envs = (("mega2", "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL", mega2_env),)
                for req_svc, req_key, req_map in required_envs:
                    if not req_map.get(req_key, "").strip():
                        raise ConfigError(
                            "ORB_ISOLATION_MISMATCH",
                            f"Missing required S3 setting {req_key} on {req_svc} for macOS project {clean_project!r}.",
                            key="deployment.project_name",
                        )
            if is_megaui and not user_named:
                for int_svc, int_key, int_val in (
                    ("mega2", "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL", mega2_env.get("MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL", "")),
                    ("megaui-next", "S3_ENDPOINT", web_env.get("S3_ENDPOINT", "")),
                ):
                    if not int_val:
                        continue
                    if not int_val.strip():
                        raise ConfigError(
                            "ORB_ISOLATION_MISMATCH",
                            f"Service {int_svc} internal endpoint {int_key} cannot be blank.",
                            key="deployment.project_name",
                        )
                    try:
                        p_int = urlsplit(int_val)
                    except ValueError:
                        p_int = None
                    if p_int is not None:
                        int_host = _canonical_orb_host(p_int.hostname)
                        try:
                            int_port = p_int.port
                        except ValueError:
                            int_port = None
                        if int_host == "rustfs":
                            if (p_int.scheme or "").lower() != "http" or int_port != schema.MACOS_RUSTFS_INTERNAL_PORT:
                                raise ConfigError(
                                    "ORB_ISOLATION_MISMATCH",
                                    f"Service {int_svc} internal endpoint {int_key} must use http://rustfs:{schema.MACOS_RUSTFS_INTERNAL_PORT}, got {int_val!r}.",
                                    key="deployment.project_name",
                                )
                        elif int_host in services and int_host != "rustfs":
                            raise ConfigError(
                                "ORB_ISOLATION_MISMATCH",
                                f"Service {int_svc} internal endpoint {int_key} targets unexpected service {int_host!r} instead of 'rustfs'.",
                                key="deployment.project_name",
                            )
            if is_megaui:
                pub_mega2 = mega2_env.get("MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL", "").strip()
                pub_web = web_env.get("S3_PUBLIC_URL", "").strip()
                if pub_mega2 and pub_web:
                    try:
                        pm = urlsplit(pub_mega2)
                        pw = urlsplit(pub_web)
                    except ValueError:
                        pm = pw = None
                    if pm is not None and pw is not None:
                        hm = _canonical_orb_host(pm.hostname)
                        hw = _canonical_orb_host(pw.hostname)
                        if (hm.endswith(".orb.local") or hw.endswith(".orb.local")) and hm != hw:
                            raise ConfigError(
                                "ORB_ISOLATION_MISMATCH",
                                f"MegaUI public S3 hosts disagree: mega2={hm!r} vs megaui-next={hw!r}.",
                                key="deployment.project_name",
                            )
        if not user_named:
            init_body = services.get("rustfs-init")
            if isinstance(init_body, dict) and init_body.get("entrypoint"):
                ep = init_body["entrypoint"]
                ep_text = " ".join(str(part) for part in ep) if isinstance(ep, (list, tuple)) else str(ep)
                for pm in re.finditer(r"http://rustfs:(\d+)", ep_text, re.IGNORECASE):
                    if pm.group(1) != str(schema.MACOS_RUSTFS_INTERNAL_PORT):
                        raise ConfigError(
                            "ORB_ISOLATION_MISMATCH",
                            f"Service rustfs-init entrypoint must use port {schema.MACOS_RUSTFS_INTERNAL_PORT}, got {pm.group(0)!r}.",
                            key="deployment.project_name",
                        )

        for svc_name, env_key in _MACOS_S3_MANAGED_ENV:
            svc_body = services.get(svc_name)
            if not isinstance(svc_body, dict):
                continue
            env_val = _env_as_dict(svc_body.get("environment")).get(env_key, "")
            if not env_val or "orb.local" not in env_val.lower():
                continue
            try:
                parsed = urlsplit(env_val)
            except ValueError:
                continue
            scheme = (parsed.scheme or "").lower()
            if scheme not in ("http", "https"):
                continue
            raw_host = (parsed.hostname or "").lower()
            canon_host = _canonical_orb_host(raw_host)
            if not canon_host.endswith(".orb.local"):
                continue
            if raw_host.endswith(".") and canon_host in managed_orb_hosts:
                raise ConfigError(
                    "ORB_ISOLATION_MISMATCH",
                    f"Service {svc_name} env {env_key} must use canonical hostname without a trailing dot, got {raw_host!r}.",
                    key="deployment.project_name",
                )
            if effective_orb != schema.DEFAULT_PROJECT and canon_host == "mega2-rustfs.orb.local":
                raise ConfigError(
                    "ORB_ISOLATION_MISMATCH",
                    f"Service {svc_name} env {env_key} uses {raw_host!r} instead of {target_host!r}.",
                    key="deployment.project_name",
                )
            if not user_named and canon_host in (target_host, "mega2-rustfs.orb.local"):
                try:
                    port = parsed.port
                except ValueError:
                    port = None
                if scheme != "http" or port != schema.MACOS_RUSTFS_INTERNAL_PORT:
                    raise ConfigError(
                        "ORB_ISOLATION_MISMATCH",
                        f"Service {svc_name} env {env_key} must use http://{target_host}:{schema.MACOS_RUSTFS_INTERNAL_PORT}, got {env_val!r}.",
                        key="deployment.project_name",
                    )
    return True


def base_model(project, authority_root, mode):
    """Construct a pre-manifest Compose label model for a deployment mode."""
    if mode not in SERVICES:
        raise ConfigError("INVALID_VALUE", "expected storage-only or megaui", key="deployment.mode")
    model = {
        "services": {name: {} for name in SERVICES[mode]},
        "networks": {"default": {}},
        "volumes": {name: {} for name in VOLUMES},
    }
    return stamp_labels(model, project, authority_root)


def _dq(value, escape_compose=True):
    text = str(value)
    schema._reject_control(None, text)
    schema._validate_utf8_string(None, text)
    if escape_compose:
        text = text.replace("$", "$$")
    return json.dumps(text, ensure_ascii=False)


_GENERATED_OVERRIDE_HEADER = "# Generated deploy-local override. Root compose files are not modified.\n"
_PORTS_OVERRIDE_MARKER = "# mega2-override-kind: ports\n"
_PORTS_OVERRIDE_HEADER = _GENERATED_OVERRIDE_HEADER + _PORTS_OVERRIDE_MARKER
_EMPTY_PORTS_OVERRIDE = _PORTS_OVERRIDE_HEADER + "services: {}\n"
_PORTS_OVERRIDE_ALLOWED_ENV_KEYS = frozenset({"PORT", "HOSTNAME", "MEGA_COLLAB_PORT", "MEGA_COLLAB_BIND"})
_PORTS_OVERRIDE_ALLOWED_SERVICES = frozenset({"postgres", "redis", "rustfs", "mega2", "megaui-collab", "megaui-next", "nginx"})


def emit_model(model):
    """Render a deterministic YAML Compose override fragment with Compose $$ escaping."""
    lines = [_GENERATED_OVERRIDE_HEADER.rstrip("\n")]
    override_kind = model.get("_override_kind")
    if override_kind:
        lines.append(f"# mega2-override-kind: {override_kind}")
    orb_project = model.get("_orb_project")
    if orb_project:
        lines.append(f"# mega2-orb-project: {orb_project}")
    lines.append("services:")
    services = model.get("services") or {}
    names = [name for name in SERVICE_ORDER if name in services]
    names.extend(name for name in services if name not in names)
    for name in names:
        body = services[name]
        lines.append(f"  {name}:")
        if body.get("image"):
            lines.append(f"    image: {_dq(body['image'])}")
        if body.get("pull_policy"):
            lines.append(f"    pull_policy: {body['pull_policy']}")
        restart = body.get("restart")
        if restart:
            if restart == "no":
                lines.append('    restart: "no"')
            else:
                lines.append(f"    restart: {restart}")
        if body.get("container_name"):
            lines.append(f"    container_name: {_dq(body['container_name'])}")
        if body.get("command"):
            rendered = ", ".join(_dq(part) for part in body["command"])
            lines.append(f"    command: [{rendered}]")
        healthcheck_test = body.get("healthcheck_test")
        if healthcheck_test is not None:
            rendered_hc = ", ".join(_dq(part) for part in healthcheck_test)
            lines.append("    healthcheck:")
            lines.append(f"      test: [{rendered_hc}]")
        environment = body.get("environment") or {}
        if environment:
            lines.append("    environment:")
            for key in sorted(environment):
                lines.append(f"      {key}: {_dq(environment[key])}")
        ports = body.get("ports_override")
        if ports is not None:
            if len(ports) == 0:
                lines.append("    ports: !override []")
            else:
                lines.append("    ports: !override")
                for item in ports:
                    if isinstance(item, dict):
                        tgt_val = item["target"]
                        tgt_str = str(tgt_val) if isinstance(tgt_val, int) else _dq(tgt_val)
                        lines.append(f"      - target: {tgt_str}")
                        if item.get("published") not in (None, ""):
                            lines.append(f"        published: {_dq(item['published'])}")
                        if item.get("host_ip") is not None:
                            lines.append(f"        host_ip: {_dq(item['host_ip'])}")
                        if item.get("protocol"):
                            lines.append(f"        protocol: {_dq(item['protocol'])}")
                        if item.get("mode"):
                            lines.append(f"        mode: {_dq(item['mode'])}")
                        if item.get("name"):
                            lines.append(f"        name: {_dq(item['name'])}")
                        if item.get("app_protocol"):
                            lines.append(f"        app_protocol: {_dq(item['app_protocol'])}")
                    else:
                        lines.append(f"      - {_dq(item)}")
        labels = body.get("labels") or {}
        if labels:
            lines.append("    labels:")
            for key in sorted(labels):
                lines.append(f"      {_dq(key, escape_compose=False)}: {_dq(labels[key])}")
    if "networks" in model:
        networks = model.get("networks") or {}
        if networks:
            lines.append("networks:")
            for name in sorted(networks):
                lines.append(f"  {name}:")
                lines.append("    labels:")
                for key in sorted(networks[name].get("labels") or {}):
                    value = networks[name]["labels"][key]
                    lines.append(f"      {_dq(key, escape_compose=False)}: {_dq(value)}")
        else:
            lines.append("networks: {}")
    if "volumes" in model:
        volumes = model.get("volumes") or {}
        if volumes:
            lines.append("volumes:")
            for name in sorted(volumes):
                lines.append(f"  {name}:")
                lines.append("    labels:")
                for key in sorted(volumes[name].get("labels") or {}):
                    value = volumes[name]["labels"][key]
                    lines.append(f"      {_dq(key, escape_compose=False)}: {_dq(value)}")
        else:
            lines.append("volumes: {}")
    lines.append("")
    return "\n".join(lines)


def _command_argv(raw_cmd):
    """Normalize a Compose command scalar or sequence into argv strings."""
    if raw_cmd is None:
        return []
    if isinstance(raw_cmd, list):
        return [str(x) for x in raw_cmd]
    if isinstance(raw_cmd, str):
        try:
            return shlex.split(raw_cmd)
        except ValueError as exc:
            raise ConfigError("INVALID_CONFIG", f"Service 'mega2' command could not be parsed: {exc}") from exc
    raise ConfigError("INVALID_CONFIG", f"Service 'mega2' command must be a list or string, got {type(raw_cmd).__name__}.")


def _cmd_flag(command, flag):
    if not isinstance(command, list):
        return None
    is_short = len(flag) == 2 and flag.startswith("-") and not flag.startswith("--")
    prefix = f"{flag}="
    for index, item in enumerate(command):
        text = str(item)
        if text == "--":
            break
        if text == flag and index + 1 < len(command):
            return str(command[index + 1])
        if text.startswith(prefix):
            return text[len(prefix):]
        if is_short and text.startswith(flag) and len(text) > 2:
            return text[2:]
    return None


def _replace_loopback_port(text, old_port, new_port):
    pattern = re.compile(r"(127\.0\.0\.1|localhost):" + re.escape(str(old_port)) + r"(?![0-9])")
    return pattern.sub(lambda match: match.group(1) + ":" + str(new_port), str(text))


def _updated_healthcheck_test(svc_cfg, old_port, new_port):
    if str(old_port) == str(new_port):
        return None
    hc = (svc_cfg or {}).get("healthcheck")
    test = hc.get("test") if isinstance(hc, dict) else None
    if isinstance(test, list):
        original = [str(item) for item in test]
        replaced = [_replace_loopback_port(item, old_port, new_port) for item in original]
        if replaced != original:
            return replaced
    elif isinstance(test, str):
        replaced = _replace_loopback_port(test, old_port, new_port)
        if replaced != test:
            return ["CMD-SHELL", replaced]
    return None


def _format_port_host(host_ip):
    text = str(host_ip).strip()
    if text.startswith("[") and text.endswith("]"):
        return text
    if ":" in text:
        return f"[{text}]"
    return text


def _port_target_value(target_raw):
    text = str(target_raw)
    return int(text) if text.isdigit() else text


_ALLOWED_PORT_PROTOCOLS = ("tcp", "udp", "sctp")
_ALLOWED_PORT_MODES = ("ingress", "host")
_MANAGED_GATEWAY_PORT_NAMES = {
    "ports.gateway_web": "mega2-gateway-web",
    "ports.gateway_git": "mega2-gateway-git",
    "ports.gateway_object": "mega2-gateway-object",
    "ports.gateway_ssh": "mega2-gateway-ssh",
}
_MANAGED_GATEWAY_PORT_NAME_SET = frozenset(_MANAGED_GATEWAY_PORT_NAMES.values())
_BRIDGE_ONLY_MANAGED_SERVICES = ("postgres", "redis", "rustfs")


def _validate_port_host_ip(raw_host, *, service=None):
    if not isinstance(raw_host, str):
        raise ConfigError("INVALID_CONFIG", f"Port host_ip in service {service!r} must be a string.")
    if not raw_host or raw_host != raw_host.strip() or "[" in raw_host or "]" in raw_host or "%" in raw_host:
        raise ConfigError("INVALID_CONFIG", f"Invalid port host_ip {raw_host!r} in service {service!r}.")
    try:
        return str(ipaddress.ip_address(raw_host))
    except ValueError as exc:
        raise ConfigError("INVALID_CONFIG", f"Invalid port host_ip {raw_host!r} in service {service!r}.") from exc


def _parse_port_range(raw, *, field_name, service=None, allow_range=True):
    ctx = f" in service {service!r}" if service is not None else ""
    if isinstance(raw, bool):
        raise ConfigError("INVALID_CONFIG", f"Port {field_name}{ctx} must not be a boolean.")
    if isinstance(raw, int):
        if 1 <= raw <= 65535:
            return (raw, raw)
        raise ConfigError("INVALID_CONFIG", f"Port {field_name}{ctx} integer {raw} is out of range 1..65535.")
    if not isinstance(raw, str):
        raise ConfigError("INVALID_CONFIG", f"Port {field_name}{ctx} must be an integer or string, got {type(raw).__name__}.")
    if not raw or raw != raw.strip():
        raise ConfigError("INVALID_CONFIG", f"Port {field_name}{ctx} must not be empty or whitespace-padded: {raw!r}.")
    if raw.isascii() and raw.isdigit():
        num = int(raw)
        if 1 <= num <= 65535:
            return (num, num)
        raise ConfigError("INVALID_CONFIG", f"Port {field_name}{ctx} {raw!r} is out of range 1..65535.")
    if allow_range and "-" in raw:
        parts = raw.split("-")
        if len(parts) == 2:
            lo_s, hi_s = parts[0], parts[1]
            if lo_s.isascii() and lo_s.isdigit() and hi_s.isascii() and hi_s.isdigit():
                lo, hi = int(lo_s), int(hi_s)
                if 1 <= lo <= hi <= 65535:
                    return (lo, hi)
    raise ConfigError("INVALID_CONFIG", f"Invalid port {field_name}{ctx}: {raw!r}.")


def _normalize_port_entries(raw_ports, *, service=None):
    if raw_ports is None:
        return []
    if not isinstance(raw_ports, list):
        ctx = f"Service {service!r} 'ports' field" if service is not None else "'ports' field"
        raise ConfigError("INVALID_CONFIG", f"{ctx} in base Compose document must be a list.")

    def _short_entry(host_ip, pub_str, tgt_str, protocol):
        proto_sfx = "" if protocol == "tcp" else f"/{protocol}"
        if host_ip is None:
            return f"{pub_str}:{tgt_str}{proto_sfx}"
        return f"{_format_port_host(host_ip)}:{pub_str}:{tgt_str}{proto_sfx}"

    entries = []
    for entry in raw_ports:
        if isinstance(entry, bool):
            raise ConfigError("INVALID_CONFIG", f"Port entry in service {service!r} must not be a boolean.")
        if isinstance(entry, int):
            t_lo, _ = _parse_port_range(entry, field_name="target", service=service, allow_range=False)
            rendered = {"target": t_lo, "protocol": "tcp", "mode": "ingress"}
            entries.append(("", "", str(t_lo), "tcp", rendered))
        elif isinstance(entry, dict):
            t_lo, _ = _parse_port_range(entry.get("target"), field_name="target", service=service, allow_range=False)
            target_str = str(t_lo)
            published_raw = entry.get("published")
            if published_raw in (None, ""):
                published_str = ""
            else:
                p_lo, p_hi = _parse_port_range(published_raw, field_name="published", service=service, allow_range=True)
                published_str = str(p_lo) if p_lo == p_hi else f"{p_lo}-{p_hi}"
            raw_host = entry.get("host_ip")
            if raw_host is None:
                host_ip = None
            else:
                host_ip = _validate_port_host_ip(raw_host, service=service)
            raw_proto = entry.get("protocol")
            if raw_proto is None:
                protocol = "tcp"
            elif not isinstance(raw_proto, str) or raw_proto.strip().lower() not in _ALLOWED_PORT_PROTOCOLS:
                raise ConfigError("INVALID_CONFIG", f"Unsupported port protocol {raw_proto!r} in service {service!r}.")
            else:
                protocol = raw_proto.strip().lower()
            raw_mode = entry.get("mode")
            if raw_mode is None:
                mode = "ingress"
            elif not isinstance(raw_mode, str) or raw_mode.strip().lower() not in _ALLOWED_PORT_MODES:
                raise ConfigError("INVALID_CONFIG", f"Unsupported port mode {raw_mode!r} in service {service!r}.")
            else:
                mode = raw_mode.strip().lower()
            name = entry.get("name")
            if name is not None and not isinstance(name, str):
                raise ConfigError("INVALID_CONFIG", f"Port name in service {service!r} must be a string.")
            app_protocol = entry.get("app_protocol")
            if app_protocol is not None and not isinstance(app_protocol, str):
                raise ConfigError("INVALID_CONFIG", f"Port app_protocol in service {service!r} must be a string.")
            if published_str and mode == "ingress" and not name and not app_protocol:
                rendered = _short_entry(host_ip, published_str, target_str, protocol)
            else:
                rendered = {"target": t_lo, "protocol": protocol, "mode": mode}
                if published_str:
                    rendered["published"] = published_str
                if host_ip is not None:
                    rendered["host_ip"] = host_ip
                if name:
                    rendered["name"] = name
                if app_protocol:
                    rendered["app_protocol"] = app_protocol
            entries.append((host_ip or "", published_str, target_str, protocol, rendered))
        elif isinstance(entry, str):
            if not entry or entry != entry.strip():
                raise ConfigError("INVALID_CONFIG", f"Port entry in service {service!r} must not be empty or whitespace-padded.")
            text = entry
            if "/" in text:
                if text.count("/") != 1:
                    raise ConfigError("INVALID_CONFIG", f"Invalid port specification {entry!r} in service {service!r}.")
                base_part, _, proto_raw = text.rpartition("/")
                if proto_raw != proto_raw.strip():
                    raise ConfigError("INVALID_CONFIG", f"Unsupported port protocol {proto_raw!r} in service {service!r}.")
                protocol = proto_raw.lower()
                if protocol not in _ALLOWED_PORT_PROTOCOLS:
                    raise ConfigError("INVALID_CONFIG", f"Unsupported port protocol {proto_raw!r} in service {service!r}.")
            else:
                base_part, protocol = text, "tcp"
            rest, sep, target = base_part.rpartition(":")
            if not sep:
                t_lo, t_hi = _parse_port_range(base_part, field_name="target", service=service, allow_range=True)
                for t_port in range(t_lo, t_hi + 1):
                    rendered = {"target": t_port, "protocol": protocol, "mode": "ingress"}
                    entries.append(("", "", str(t_port), protocol, rendered))
                continue
            t_lo, t_hi = _parse_port_range(target, field_name="target", service=service, allow_range=True)
            if rest.startswith("["):
                close_idx = rest.find("]")
                if close_idx < 0:
                    raise ConfigError("INVALID_CONFIG", f"Malformed IPv6 host in port entry {entry!r} in service {service!r}.")
                host_ip = _validate_port_host_ip(rest[1:close_idx], service=service)
                after = rest[close_idx + 1:]
                if not after.startswith(":"):
                    raise ConfigError("INVALID_CONFIG", f"Malformed host:published separator in port entry {entry!r} in service {service!r}.")
                pub_clean = after[1:]
            elif ":" in rest:
                if rest.count(":") != 1:
                    raise ConfigError("INVALID_CONFIG", f"Invalid port specification {entry!r} in service {service!r}.")
                host_raw, _, pub_clean = rest.rpartition(":")
                if "[" in host_raw or "]" in host_raw:
                    raise ConfigError("INVALID_CONFIG", f"Malformed host in port entry {entry!r} in service {service!r}.")
                host_ip = _validate_port_host_ip(host_raw, service=service) if host_raw != "" else None
            else:
                if "[" in rest or "]" in rest:
                    raise ConfigError("INVALID_CONFIG", f"Malformed host in port entry {entry!r} in service {service!r}.")
                host_ip = None
                pub_clean = rest
            if not pub_clean:
                for t_port in range(t_lo, t_hi + 1):
                    rendered = {"target": t_port, "protocol": protocol, "mode": "ingress"}
                    if host_ip is not None:
                        rendered["host_ip"] = host_ip
                    entries.append((host_ip or "", "", str(t_port), protocol, rendered))
                continue
            p_lo, p_hi = _parse_port_range(pub_clean, field_name="published", service=service, allow_range=True)
            if t_lo == t_hi:
                pub_str = str(p_lo) if p_lo == p_hi else f"{p_lo}-{p_hi}"
                tgt_str = str(t_lo)
                entries.append((host_ip or "", pub_str, tgt_str, protocol, _short_entry(host_ip, pub_str, tgt_str, protocol)))
            elif (p_hi - p_lo) == (t_hi - t_lo):
                for offset in range(t_hi - t_lo + 1):
                    pub_str = str(p_lo + offset)
                    tgt_str = str(t_lo + offset)
                    entries.append((host_ip or "", pub_str, tgt_str, protocol, _short_entry(host_ip, pub_str, tgt_str, protocol)))
            else:
                raise ConfigError(
                    "INVALID_CONFIG",
                    f"Incompatible host/container port ranges in {entry!r} for service {service!r}.",
                )
        else:
            raise ConfigError(
                "INVALID_CONFIG",
                f"Port entry in service {service!r} must be an int, string, or mapping, got {type(entry).__name__}.",
            )
    return entries


def _infer_base_platform_and_mode(config):
    raw_services = config["services"]
    host_flags = {
        svc: ((raw_services[svc].get("network_mode") or "") == "host")
        for svc in ("mega2", "megaui-next", "megaui-collab", "nginx")
        if svc in raw_services
    }
    if len(set(host_flags.values())) > 1:
        raise ConfigError(
            "INVALID_CONFIG",
            "Base Compose document mixes host and bridge network modes across managed services.",
        )
    inferred_platform = ("linux" if next(iter(host_flags.values())) else "macos") if host_flags else None
    if "megaui-next" in raw_services or "megaui-collab" in raw_services:
        inferred_mode = "megaui"
    elif "mega2" in raw_services:
        inferred_mode = "storage-only"
    else:
        inferred_mode = None
    return inferred_platform, inferred_mode


def _reconcile_base_platform_and_mode(state, config, *, run_derive=True):
    inferred_platform, inferred_mode = _infer_base_platform_and_mode(config)
    vstates = state.get("value_states") or {}
    platform_explicit = vstates.get("deployment.platform") == "explicit"
    mode_explicit = vstates.get("deployment.mode") == "explicit"
    current_platform = state["values"].get("deployment.platform")
    current_mode = state["values"].get("deployment.mode")

    if inferred_platform is not None:
        if platform_explicit and current_platform != inferred_platform:
            raise ConfigError(
                "INVALID_CONFIG",
                f"Configured deployment.platform={current_platform!r} conflicts with base Compose network model (expected {inferred_platform!r}).",
                key="deployment.platform",
            )
    elif not platform_explicit:
        raise ConfigError(
            "INVALID_CONFIG",
            "Base Compose document does not identify deployment platform; specify deployment.platform (--platform linux or --platform macos) explicitly.",
            key="deployment.platform",
        )

    if inferred_mode is not None and mode_explicit and current_mode != inferred_mode:
        raise ConfigError(
            "INVALID_CONFIG",
            f"Configured deployment.mode={current_mode!r} conflicts with base Compose services (expected {inferred_mode!r}).",
            key="deployment.mode",
        )

    need_platform = inferred_platform is not None and not platform_explicit and current_platform != inferred_platform
    need_mode = inferred_mode is not None and not mode_explicit and current_mode != inferred_mode
    if not (need_platform or need_mode):
        return state

    effective = copy.deepcopy(state)
    if need_platform:
        effective["values"]["deployment.platform"] = inferred_platform
    if need_mode:
        effective["values"]["deployment.mode"] = inferred_mode
    if run_derive:
        schema.derive_values(effective, environ={})
    return effective


def _prepare_prior_state(prior_state, config, *, run_derive=True):
    if config is not None:
        inferred_platform, _ = _infer_base_platform_and_mode(config)
        vstates = prior_state.get("value_states") or {}
        if (
            inferred_platform is not None
            and vstates.get("deployment.platform") != "explicit"
            and prior_state["values"].get("deployment.platform") != inferred_platform
        ):
            prior_state = copy.deepcopy(prior_state)
            prior_state["values"]["deployment.platform"] = inferred_platform
            if run_derive:
                schema.derive_values(prior_state, environ={})
    return prior_state


def _validate_base_compose_config(config):
    if not isinstance(config, dict) or not isinstance(config.get("services"), dict) or not config["services"]:
        raise ConfigError(
            "INVALID_CONFIG",
            "Base Compose document must be a JSON object with a non-empty 'services' mapping.",
        )
    for svc_name, svc_body in config["services"].items():
        if not isinstance(svc_body, dict):
            raise ConfigError(
                "INVALID_CONFIG",
                f"Service entry {svc_name!r} in base Compose document must be an object.",
            )
        if svc_name in _BRIDGE_ONLY_MANAGED_SERVICES and (svc_body.get("network_mode") or "") == "host":
            raise ConfigError(
                "INVALID_CONFIG",
                f"Service {svc_name!r} requires bridge port publishing and cannot use network_mode='host'.",
            )
        if "ports" in svc_body and svc_body["ports"] is not None:
            _normalize_port_entries(svc_body["ports"], service=svc_name)
    _infer_base_platform_and_mode(config)


def _default_base_compose_config(platform, mode):
    is_linux = platform == "linux"
    services = {
        "postgres": {
            "ports": [{"host_ip": "127.0.0.1", "published": "15433", "target": 5432}] if is_linux else [],
        },
        "redis": {
            "ports": [{"host_ip": "127.0.0.1", "published": "16380", "target": 6379}] if is_linux else [],
        },
        "rustfs": {
            "ports": [{"host_ip": "127.0.0.1", "published": "29000", "target": 9000}] if is_linux else [],
        },
        "rustfs-init": {},
        "mega2": {
            **({"network_mode": "host"} if is_linux else {"ports": [{"host_ip": "127.0.0.1", "published": "9000", "target": 8000}]}),
            "command": ["service", "http", "--host", "127.0.0.1" if is_linux else "0.0.0.0", "-p", "9000" if is_linux else "8000"],
            "healthcheck": {"test": ["CMD", "curl", "-fsS", f"http://127.0.0.1:{9000 if is_linux else 8000}/api/openapi.json"]},
        },
    }
    if mode == "megaui":
        services["website-db-init"] = {"network_mode": "host"} if is_linux else {}
        services["megaui-collab"] = {
            **({"network_mode": "host"} if is_linux else {"ports": [{"host_ip": "127.0.0.1", "published": "7002", "target": 7002}]}),
            "environment": {"MEGA_COLLAB_PORT": "7002", "MEGA_COLLAB_BIND": "127.0.0.1" if is_linux else "0.0.0.0"},
            "healthcheck": {"test": ["CMD", "wget", "-qO-", "http://127.0.0.1:7002/health"]},
        }
        services["megaui-next"] = {
            **({"network_mode": "host"} if is_linux else {"ports": [{"host_ip": "127.0.0.1", "published": "7001", "target": 7001}]}),
            "environment": {"PORT": "7001", "HOSTNAME": "127.0.0.1" if is_linux else "0.0.0.0"},
            "healthcheck": {"test": ["CMD-SHELL", "node -e \"fetch('http://127.0.0.1:7001/api/health').then(r => process.exit(r.ok ? 0 : 1)).catch(() => process.exit(1))\""]},
        }
    return {"services": services}


def _host_ips_overlap(ip_a, ip_b):
    """Return True when two normalized host bind IPs collide (treating empty/unspecified as wildcard)."""
    norm_a = "" if not ip_a else str(ipaddress.ip_address(ip_a))
    norm_b = "" if not ip_b else str(ipaddress.ip_address(ip_b))
    if not norm_a or not norm_b:
        return True
    addr_a = ipaddress.ip_address(norm_a)
    addr_b = ipaddress.ip_address(norm_b)
    return addr_a == addr_b or addr_a.is_unspecified or addr_b.is_unspecified


def _validate_retained_port_conflicts(bindings, retained_publications):
    """Reject active managed roles that collide on (protocol, host_ip, host_port) with retained ports."""
    if not retained_publications:
        return
    conflicts = []
    for binding in bindings:
        if not binding.get("active"):
            continue
        host_port = int(binding["host_port"])
        bind_ip = binding["bind_ip"]
        for svc_name, host_ip, pub_str, tgt, proto in retained_publications:
            if not pub_str or proto != "tcp":
                continue
            pub_lo, pub_hi = _parse_port_range(pub_str, field_name="published", service=svc_name, allow_range=True)
            if not (pub_lo <= host_port <= pub_hi):
                continue
            if not _host_ips_overlap(bind_ip, host_ip):
                continue
            conflicts.append({
                "key": binding["key"],
                "service": svc_name,
                "host_port": host_port,
                "bind_ip": bind_ip,
                "retained_host_ip": host_ip or "0.0.0.0",
                "retained_published": pub_str,
                "retained_target": tgt,
                "protocol": proto,
            })
    if conflicts:
        parts = [
            (
                f"{item['key']} on port {item['host_port']} ({item['bind_ip']}) collides with retained "
                f"{item['service']} port {item['retained_host_ip']}:{item['retained_published']}:{item['retained_target']}/{item['protocol']}"
            )
            for item in conflicts
        ]
        raise ConfigError(
            "PORT_CONFLICT",
            "Active port role conflict with retained base port: " + "; ".join(parts) + ".",
            key=conflicts[0]["key"],
            details={"conflicts": conflicts},
        )


def _mega2_http_port_from_cmd(base_cmd, *, default):
    """Extract and validate Mega2 HTTP listener port from command argv across Clap flag forms."""
    raw_http = _cmd_flag(base_cmd, "-p")
    if raw_http is None:
        raw_http = _cmd_flag(base_cmd, "--port")
    if raw_http is None:
        return str(default)
    return str(_parse_port_range(raw_http, field_name="http_port", service="mega2", allow_range=False)[0])


def _bridge_service_target_ports(svc_name, svc_cfg, ssh_enabled):
    """Resolve active container listener ports for bridge-published services."""
    if svc_name == "mega2":
        base_cmd = _command_argv(svc_cfg.get("command"))
        http_port = _mega2_http_port_from_cmd(base_cmd, default="8000")
        raw_ssh = _cmd_flag(base_cmd, "--ssh-port")
        ssh_port = (
            str(_parse_port_range(raw_ssh, field_name="ssh_port", service=svc_name, allow_range=False)[0])
            if raw_ssh is not None
            else "2222"
        )
        if ssh_enabled and http_port == ssh_port:
            raise ConfigError(
                "INVALID_CONFIG",
                f"Service 'mega2' HTTP and SSH container listener ports collide on {http_port}.",
            )
        return {"ports.mega2_http": http_port, "ports.mega2_ssh": ssh_port}
    if svc_name == "megaui-next":
        env_map = _env_as_dict(svc_cfg.get("environment"))
        raw_port = env_map.get("PORT")
        web_port = (
            str(_parse_port_range(raw_port, field_name="PORT", service=svc_name, allow_range=False)[0])
            if raw_port not in (None, "")
            else "7001"
        )
        return {"ports.web": web_port}
    if svc_name == "megaui-collab":
        env_map = _env_as_dict(svc_cfg.get("environment"))
        raw_port = env_map.get("MEGA_COLLAB_PORT")
        collab_port = (
            str(_parse_port_range(raw_port, field_name="MEGA_COLLAB_PORT", service=svc_name, allow_range=False)[0])
            if raw_port not in (None, "")
            else "7002"
        )
        return {"ports.collab": collab_port}
    return {}


def ports_override_model(state, config=None, *, include_gateway=False, prior_state=None):
    """Build a Compose override model for all active port roles using `!override` port sequences."""
    if config is not None:
        _validate_base_compose_config(config)
        state = _reconcile_base_platform_and_mode(state, config, run_derive=True)
    bindings = schema.validate_port_bindings(state)
    prior_nginx_targets = set()
    if prior_state is not None:
        prior_state = _prepare_prior_state(prior_state, config, run_derive=True)
        prior_bindings = schema.validate_port_bindings(prior_state)
        prior_nginx_targets = {
            (str(b["container_port"]), "tcp")
            for b in prior_bindings
            if b["active"] and b["service"] == "nginx"
        }
    values = state["values"]
    platform = values["deployment.platform"]
    mode = values["deployment.mode"]
    ssh_enabled = bool(values.get("ssh.enabled"))

    base_config = config if config is not None else _default_base_compose_config(platform, mode)
    raw_services = base_config.get("services") or {}

    by_service = {}
    for binding in bindings:
        if binding["active"]:
            by_service.setdefault(binding["service"], []).append(binding)

    managed_services = {spec["service"] for spec in schema.PORT_ROLES.values()}
    services_out = {}
    retained_publications = []
    for svc_name in SERVICE_ORDER:
        if svc_name not in managed_services:
            continue
        svc_bindings = by_service.get(svc_name) or []
        svc_cfg = raw_services.get(svc_name)
        if svc_cfg is None:
            if svc_name == "nginx" and include_gateway and svc_bindings:
                svc_cfg = {"network_mode": "host"} if platform == "linux" else {"ports": []}
            else:
                continue

        is_host_net = (svc_cfg.get("network_mode") or "") == "host"
        if not is_host_net:
            role_targets = _bridge_service_target_ports(svc_name, svc_cfg, ssh_enabled)
            managed_targets = {
                (str(role_targets.get(spec["key"], spec["container_port"])), "tcp")
                for spec in schema.PORT_ROLES.values()
                if spec["service"] == svc_name
            } | {
                (str(role_targets.get(b["key"], b["container_port"])), "tcp") for b in svc_bindings
            }
            if svc_name == "nginx":
                managed_targets |= prior_nginx_targets
            current_entries = _normalize_port_entries(svc_cfg.get("ports"), service=svc_name)
            current_specs = [item[4] for item in current_entries]
            if svc_name == "nginx":
                desired_specs = [
                    {
                        "target": int(b["container_port"]),
                        "protocol": "tcp",
                        "mode": "ingress",
                        "published": str(b["host_port"]),
                        "host_ip": b["bind_ip"],
                        "name": _MANAGED_GATEWAY_PORT_NAMES[b["key"]],
                    }
                    for b in svc_bindings
                ]
            else:
                desired_specs = [
                    f"{b['bind_ip']}:{b['host_port']}:{role_targets.get(b['key'], b['container_port'])}"
                    for b in svc_bindings
                ]
            for host_ip, pub_str, tgt, proto, rendered_item in current_entries:
                if svc_name != "nginx":
                    if (tgt, proto) not in managed_targets:
                        desired_specs.append(rendered_item)
                        retained_publications.append((svc_name, host_ip, pub_str, tgt, proto))
                    continue
                entry_name = rendered_item.get("name") if isinstance(rendered_item, dict) else None
                if entry_name in _MANAGED_GATEWAY_PORT_NAME_SET:
                    continue
                if entry_name is None and (tgt, proto) in managed_targets:
                    continue
                if proto != "tcp" or entry_name is not None:
                    desired_specs.append(rendered_item)
                    retained_publications.append((svc_name, host_ip, pub_str, tgt, proto))
                elif pub_str == tgt and tgt.isdigit() and 1024 <= int(tgt) <= 65535:
                    raise ConfigError(
                        "INVALID_CONFIG",
                        f"Ambiguous unnamed nginx TCP port {rendered_item!r} cannot be classified as gateway-managed or unmanaged; tag custom ports with 'name' or supply prior state.",
                        key="ports.gateway_web",
                    )
                else:
                    desired_specs.append(rendered_item)
                    retained_publications.append((svc_name, host_ip, pub_str, tgt, proto))
            if desired_specs != current_specs:
                services_out.setdefault(svc_name, {})["ports_override"] = desired_specs

            if svc_name == "mega2":
                base_cmd = _command_argv(svc_cfg.get("command"))
                prefix = base_cmd[: base_cmd.index("service")] if "service" in base_cmd else []
                base_host = _cmd_flag(base_cmd, "--host") or "0.0.0.0"
                base_http_port = role_targets["ports.mega2_http"]
                base_ssh_port = role_targets["ports.mega2_ssh"]
                if ssh_enabled:
                    desired_cmd = prefix + [
                        "service", "multi", "http", "ssh",
                        "--host", base_host,
                        "-p", base_http_port,
                        "--ssh-port", base_ssh_port,
                    ]
                    if desired_cmd != base_cmd:
                        services_out.setdefault(svc_name, {})["command"] = desired_cmd
                elif "ssh" in base_cmd or _cmd_flag(base_cmd, "--ssh-port") is not None:
                    desired_cmd = prefix + ["service", "http", "--host", base_host, "-p", base_http_port]
                    if desired_cmd != base_cmd:
                        services_out.setdefault(svc_name, {})["command"] = desired_cmd
            continue

        # Linux host-network listeners (cannot use `ports:` under `network_mode: host`).
        if svc_name == "mega2":
            http_binding = next((b for b in svc_bindings if b["key"] == "ports.mega2_http"), None)
            ssh_binding = next((b for b in svc_bindings if b["key"] == "ports.mega2_ssh"), None)
            if http_binding is None:
                continue
            new_http = str(http_binding["host_port"])
            base_cmd = _command_argv(svc_cfg.get("command"))
            prefix = base_cmd[: base_cmd.index("service")] if "service" in base_cmd else []
            old_http = _mega2_http_port_from_cmd(base_cmd, default="8000")
            if ssh_enabled and ssh_binding is not None:
                desired_cmd = prefix + [
                    "service", "multi", "http", "ssh",
                    "--host", "127.0.0.1",
                    "-p", new_http,
                    "--ssh-port", str(ssh_binding["host_port"]),
                ]
            else:
                desired_cmd = prefix + ["service", "http", "--host", "127.0.0.1", "-p", new_http]
            if desired_cmd != base_cmd:
                services_out.setdefault(svc_name, {})["command"] = desired_cmd
            hc_test = _updated_healthcheck_test(svc_cfg, old_http, new_http)
            if hc_test is not None:
                services_out.setdefault(svc_name, {})["healthcheck_test"] = hc_test
        elif svc_name in ("megaui-next", "megaui-collab"):
            role_key, port_env, default_port, bind_env = (
                ("ports.web", "PORT", "7001", "HOSTNAME")
                if svc_name == "megaui-next"
                else ("ports.collab", "MEGA_COLLAB_PORT", "7002", "MEGA_COLLAB_BIND")
            )
            svc_binding = next((b for b in svc_bindings if b["key"] == role_key), None)
            if svc_binding is None:
                continue
            env_map = _env_as_dict(svc_cfg.get("environment"))
            old_port = str(env_map.get(port_env) or default_port)
            new_port = str(svc_binding["host_port"])
            env_out = {}
            if new_port != old_port:
                env_out[port_env] = new_port
            if env_map.get(bind_env) != "127.0.0.1":
                env_out[bind_env] = "127.0.0.1"
            if env_out:
                services_out.setdefault(svc_name, {}).setdefault("environment", {}).update(env_out)
            if new_port != old_port:
                hc_test = _updated_healthcheck_test(svc_cfg, old_port, new_port)
                if hc_test is not None:
                    services_out.setdefault(svc_name, {})["healthcheck_test"] = hc_test

    for svc_name in sorted(raw_services):
        if svc_name in managed_services:
            continue
        svc_cfg = raw_services.get(svc_name)
        if not isinstance(svc_cfg, dict) or (svc_cfg.get("network_mode") or "") == "host":
            continue
        for host_ip, pub_str, tgt, proto, _ in _normalize_port_entries(svc_cfg.get("ports"), service=svc_name):
            retained_publications.append((svc_name, host_ip, pub_str, tgt, proto))
    _validate_retained_port_conflicts(bindings, retained_publications)

    return {"services": services_out}


def render_ports_override(state, config=None, *, include_gateway=False, prior_state=None):
    """Render deterministic Compose YAML with `!override` port lists, or `""` when unchanged."""
    model = ports_override_model(state, config=config, include_gateway=include_gateway, prior_state=prior_state)
    if not model["services"]:
        return ""
    return emit_model({**model, "_override_kind": "ports"})


def _is_legacy_ports_override_content(text):
    """Return True if text matches a legacy generic-header file produced strictly by ports-override."""
    if not text.startswith(_GENERATED_OVERRIDE_HEADER):
        return False
    lines = text.splitlines()
    if len(lines) < 2:
        return False
    if lines == [_GENERATED_OVERRIDE_HEADER.rstrip("\n"), "services: {}"]:
        return True
    if lines[1] != "services:":
        return False
    cur_svc = None
    in_section = None
    saw_ports_feature = False
    for line in lines[2:]:
        if not line or not line.startswith(" "):
            return False
        if line.startswith("  ") and not line.startswith("   ") and line.endswith(":"):
            svc = line[2:-1]
            if svc not in _PORTS_OVERRIDE_ALLOWED_SERVICES:
                return False
            cur_svc = svc
            in_section = None
            continue
        if cur_svc is None:
            return False
        if line in ("    ports: !override []", "    ports: !override"):
            in_section = "ports" if line == "    ports: !override" else None
            saw_ports_feature = True
            continue
        if line.startswith("    command: [") and line.endswith("]") and cur_svc == "mega2":
            in_section = None
            saw_ports_feature = True
            continue
        if line == "    healthcheck:" and cur_svc in ("mega2", "megaui-next", "megaui-collab"):
            in_section = "healthcheck"
            continue
        if line == "    environment:" and cur_svc in ("megaui-next", "megaui-collab"):
            in_section = "environment"
            continue
        if in_section == "ports":
            if line.startswith("      - ") or line.startswith("        "):
                continue
            return False
        if in_section == "healthcheck":
            if line.startswith("      test: [") and line.endswith("]"):
                in_section = None
                saw_ports_feature = True
                continue
            return False
        if in_section == "environment":
            if line.startswith("      ") and not line.startswith("       ") and ": " in line:
                env_key = line[6:].split(": ", 1)[0]
                if env_key in _PORTS_OVERRIDE_ALLOWED_ENV_KEYS:
                    saw_ports_feature = True
                    continue
            return False
        return False
    return saw_ports_feature


def model_from_compose_config(config, project, authority_root, platform=None, orb_project=None):
    """Build a pre-manifest label + macOS Orb isolation model after rejecting forbidden input labels."""
    clean_project = resolve_project_name(cli_project=project)
    raw_services = config.get("services") or {}
    raw_networks = config.get("networks") or {"default": {}}
    raw_volumes = config.get("volumes") or {}
    for col_name, col in (("services", raw_services), ("networks", raw_networks), ("volumes", raw_volumes)):
        for res_name, res_body in col.items():
            for key in _extract_label_keys((res_body or {}).get("labels")):
                if _is_forbidden_label(key):
                    raise ConfigError(
                        "FORBIDDEN_PREMANIFEST_LABEL",
                        f"Forbidden pre-manifest label {key!r} present on {col_name}/{res_name}.",
                    )
    services = {name: {} for name in raw_services}
    networks = {name: {} for name in raw_networks}
    volumes = {name: {} for name in raw_volumes}
    if not networks:
        networks = {"default": {}}
    model = {"services": services, "networks": networks, "volumes": volumes}
    apply_macos_orb_isolation(model, config, orb_project or clean_project, platform=platform)
    return stamp_labels(model, clean_project, authority_root)


def _detect_repo_root():
    """Locate the checkout that owns the root Compose templates (never a temp runtime dir)."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if os.path.isfile(str(parent / ROOT_COMPOSE_NAMES[0])):
            return parent
    return None


def assert_writable_output(dest, repo_root=None):
    """Refuse writes to any root Compose file or anywhere inside the checkout."""
    path = schema._assert_no_symlink_path(dest).resolve()
    if path.name in ROOT_COMPOSE_NAMES:
        raise ConfigError(
            "ROOT_COMPOSE_IMMUTABLE",
            "Root compose files cannot be modified.",
        )
    root = schema._assert_no_symlink_path(repo_root).resolve() if repo_root is not None else _detect_repo_root()
    if root is not None and (path == root or root in path.parents):
        raise ConfigError(
            "ROOT_COMPOSE_IMMUTABLE",
            "Refusing to write inside the deploy-local worktree.",
        )
    return path


def _atomic_write_bytes(path, payload, mode=0o600, key="deployment.deploy_dir"):
    temporary = None
    fd = -1
    try:
        fd, temporary = tempfile.mkstemp(prefix=_ATOMIC_TMP_PREFIX, dir=str(path.parent))
        try:
            os.fchmod(fd, mode)
            view = memoryview(payload)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write")
                written += n
            os.fsync(fd)
        finally:
            os.close(fd)
            fd = -1
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        os.chmod(path, mode)
    except OSError as exc:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        raise ConfigError(
            "BIND_PATH_UNCREATABLE",
            f"Cannot write file {path}: {exc.strerror or exc}.",
            key=key,
        ) from exc
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        raise
    return path


def write_generated(dest, text, repo_root=None, mode=0o600):
    """Atomically write generated Compose override output outside the repository."""
    path = assert_writable_output(dest, repo_root=repo_root)
    payload = text.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    return _atomic_write_bytes(path, payload, mode=mode)


def plan_orb_dns_probe(
    project,
    phase="first-install",
    target_container_exists=False,
    image=DEFAULT_PROBE_IMAGE,
    pull_policy="missing",
):
    """First install probes .orb.local with a bounded DNS-safe temp container name."""
    del target_container_exists
    clean = resolve_project_name(cli_project=project)
    target_container = rustfs_container_name(clean)
    target_hostname = target_container + ".orb.local"
    if phase == "first-install":
        proj_hash = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:12]
        probe_container = f"mega2-orb-probe-{proj_hash}"
        probe_hostname = f"{probe_container}.orb.local"
        return {
            "method": "temporary-probe-container",
            "depends_on_target": False,
            "blocks_on_missing_target": False,
            "target_container": None,
            "target_hostname": target_hostname,
            "hostname": probe_hostname,
            "probe": {
                "image": image,
                "pull_policy": pull_policy,
                "container_name": probe_container,
                "network_mode": "bridge",
                "entrypoint": "/bin/sh",
                "command": [
                    "-c",
                    'i=0; while [ "$i" -lt 3 ]; do nslookup "$1" && exit 0; i=$((i+1)); [ "$i" -lt 3 ] && sleep 1; done; exit 1',
                    "_",
                    probe_hostname,
                ],
                "remove": True,
                "depends_on": [],
            },
        }
    if phase == "rustfs-ready":
        return {
            "method": "after-rustfs-ready",
            "depends_on_target": True,
            "blocks_on_missing_target": False,
            "target_container": target_container,
            "target_hostname": target_hostname,
            "hostname": target_hostname,
            "probe": None,
        }
    raise ConfigError("INVALID_VALUE", "Unknown Orb DNS probe phase.", key="deployment.platform")


def _canonical_physical_path(path_str):
    """Resolve symlinks and on-disk case (via macOS F_GETPATH) up through nearest existing ancestor."""
    real = os.path.realpath(path_str)
    cur = Path(real)
    tail = []
    while not os.path.exists(cur) and cur != cur.parent:
        tail.append(cur.name)
        cur = cur.parent
    anc = str(cur)
    if sys.platform == "darwin" and os.path.exists(anc):
        try:
            fd = os.open(anc, os.O_RDONLY)
            try:
                buf = fcntl.fcntl(fd, 50, b"\x00" * 1024)
                on_disk = buf.split(b"\x00", 1)[0].decode("utf-8")
                if on_disk.startswith("/"):
                    anc = on_disk
            finally:
                os.close(fd)
        except (OSError, ValueError):
            pass
    for part in reversed(tail):
        anc = os.path.join(anc, part)
    return os.path.normpath(anc)


def _is_case_insensitive_dir(anc_dir):
    """Zero-write case-insensitivity probe on same filesystem device."""
    if sys.platform == "darwin" and os.path.exists(anc_dir):
        try:
            # Darwin _PC_CASE_SENSITIVE (11): 0 => case-insensitive, 1 => case-sensitive.
            cs = os.pathconf(anc_dir, 11)
            if cs in (0, 1):
                return cs == 0
        except (OSError, ValueError):
            pass
    try:
        target_dev = os.stat(anc_dir).st_dev
    except OSError:
        return sys.platform == "darwin"
    probe = Path(anc_dir)
    saw_dev_entry = False
    cur = probe
    while True:
        try:
            if os.stat(cur).st_dev != target_dev:
                break
            if cur == cur.parent or os.stat(cur.parent).st_dev != target_dev:
                break
        except OSError:
            break
        name = cur.name
        if any(("a" <= ch <= "z") or ("A" <= ch <= "Z") for ch in name):
            saw_dev_entry = True
            alt = cur.parent / name.swapcase()
            try:
                return os.path.exists(alt) and os.path.samefile(cur, alt)
            except OSError:
                return False
        cur = cur.parent
    try:
        with os.scandir(probe) as it:
            for idx, entry in enumerate(it):
                if idx >= 64:
                    break
                if not any(("a" <= ch <= "z") or ("A" <= ch <= "Z") for ch in entry.name):
                    continue
                try:
                    if os.stat(entry.path, follow_symlinks=False).st_dev != target_dev:
                        continue
                except OSError:
                    continue
                saw_dev_entry = True
                alt = probe / entry.name.swapcase()
                try:
                    return os.path.exists(alt) and os.path.samefile(entry.path, alt)
                except OSError:
                    return False
    except OSError:
        pass
    return sys.platform == "darwin" if not saw_dev_entry else False


_NON_JSON_AUTHORITY_EVIDENCE = ("scope-labels.yml", "install.lock", "deploy-local.compose.yml")
_AUTHORITY_EVIDENCE = (".mega2-scope.json",) + _NON_JSON_AUTHORITY_EVIDENCE


def _fold_case_name(name):
    return unicodedata.normalize("NFD", name).casefold()


def _is_secrets_dir_name(dir_path):
    """Return True if dir_path is a 'secrets' root (case/Unicode-folded only on case-insensitive filesystems)."""
    if not dir_path:
        return False
    name = os.path.basename(dir_path)
    if name == "secrets":
        return True
    if _fold_case_name(name) != "secrets":
        return False
    anc = _nearest_existing_ancestor(dir_path)
    return _is_case_insensitive_dir(str(anc))


def _compare_path_key(phys_path):
    """Return comparison key folding case + NFD Unicode when nearest existing ancestor is case-insensitive."""
    norm = os.path.normpath(phys_path)
    anc = _nearest_existing_ancestor(norm)
    if _is_case_insensitive_dir(str(anc)):
        return _fold_case_name(norm)
    return norm


def _fs_path_limits(anc_dir):
    default_name_max = 255
    default_path_max = 1024 if sys.platform == "darwin" else 4096
    try:
        name_max = os.pathconf(str(anc_dir), "PC_NAME_MAX")
        if not isinstance(name_max, int) or name_max <= 0:
            name_max = default_name_max
    except (OSError, ValueError, AttributeError):
        name_max = default_name_max
    try:
        path_max = os.pathconf(str(anc_dir), "PC_PATH_MAX")
        if not isinstance(path_max, int) or path_max <= 0:
            path_max = default_path_max
    except (OSError, ValueError, AttributeError):
        path_max = default_path_max
    return name_max, max(1, path_max - 1)


def _name_too_long(anc_dir, name):
    """Ask the target filesystem directly: APFS/HFS+/exFAT count characters while Linux counts bytes."""
    try:
        os.lstat(os.path.join(str(anc_dir), name))
    except OSError as exc:
        return exc.errno == errno.ENAMETOOLONG
    return False


def _validate_fs_path_limits(path_str, key, kind, *, check_parent_files=(), check_child_files=()):
    norm = os.path.normpath(path_str)
    anc = _nearest_existing_ancestor(norm)
    name_max, max_path_bytes = _fs_path_limits(str(anc))
    if len(os.fsencode(norm)) > max_path_bytes:
        raise ConfigError(
            "BIND_PATH_UNCREATABLE",
            f"{kind} exceeds filesystem PATH_MAX ({max_path_bytes} usable bytes): {norm}",
            key=key,
        )
    cur = Path("/")
    for part in Path(norm).parts[1:]:
        if not part:
            continue
        cur = cur / part
        cur_s = str(cur)
        try:
            os.lstat(cur_s)
            continue
        except OSError as exc:
            if exc.errno == errno.ENAMETOOLONG:
                raise ConfigError(
                    "BIND_PATH_UNCREATABLE",
                    f"{kind} component {part!r} exceeds filesystem NAME_MAX ({name_max}).",
                    key=key,
                ) from exc
            if exc.errno == errno.ELOOP:
                raise ConfigError(
                    "UNSAFE_PATH",
                    f"{kind} exceeds symlink traversal limit or loops at: {cur_s}",
                    key=key,
                ) from exc
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                if len(os.fsencode(part)) > name_max and _name_too_long(anc, part):
                    raise ConfigError(
                        "BIND_PATH_UNCREATABLE",
                        f"{kind} component {part!r} exceeds filesystem NAME_MAX ({name_max}).",
                        key=key,
                    ) from exc
    parent = os.path.dirname(norm)
    for fname in check_parent_files:
        if not fname:
            continue
        if len(os.fsencode(fname)) > name_max and _name_too_long(anc, fname):
            raise ConfigError(
                "BIND_PATH_UNCREATABLE",
                f"{kind} parent helper filename {fname!r} exceeds filesystem NAME_MAX ({name_max}).",
                key=key,
            )
        joined = os.path.join(parent, fname) if parent != "/" else "/" + fname
        if len(os.fsencode(joined)) > max_path_bytes:
            raise ConfigError(
                "BIND_PATH_UNCREATABLE",
                f"{kind} parent helper path exceeds filesystem PATH_MAX ({max_path_bytes} usable bytes): {joined}",
                key=key,
            )
    for fname in check_child_files:
        if not fname:
            continue
        if len(os.fsencode(fname)) > name_max and _name_too_long(anc, fname):
            raise ConfigError(
                "BIND_PATH_UNCREATABLE",
                f"{kind} helper filename {fname!r} exceeds filesystem NAME_MAX ({name_max}).",
                key=key,
            )
        joined = os.path.join(norm, fname) if norm != "/" else "/" + fname
        if len(os.fsencode(joined)) > max_path_bytes:
            raise ConfigError(
                "BIND_PATH_UNCREATABLE",
                f"{kind} helper path exceeds filesystem PATH_MAX ({max_path_bytes} usable bytes): {joined}",
                key=key,
            )


def _check_prefix_components(absp, key, kind):
    """Reject dangling/cyclic symlinks, non-directory intermediates, and overlong paths before lock/wipe."""
    cur = Path("/")
    for part in Path(absp).parts[1:]:
        if not part:
            continue
        cur = cur / part
        cur_s = str(cur)
        try:
            lst = os.lstat(cur_s)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.EACCES, errno.EPERM):
                continue
            if exc.errno == errno.ENOTDIR:
                raise ConfigError(
                    "INVALID_VALUE",
                    f"{kind} component has a non-directory ancestor: {cur_s}",
                    key=key,
                ) from exc
            if exc.errno == errno.ELOOP:
                raise ConfigError(
                    "UNSAFE_PATH",
                    f"{kind} exceeds symlink traversal limit or loops at: {cur_s}",
                    key=key,
                ) from exc
            if exc.errno == errno.ENAMETOOLONG:
                raise ConfigError(
                    "BIND_PATH_UNCREATABLE",
                    f"{kind} exceeds filesystem path or component length limit at: {cur_s}",
                    key=key,
                ) from exc
            raise ConfigError(
                "BIND_PATH_UNCREATABLE",
                f"Cannot inspect {kind.lower()} component {cur_s}: {exc.strerror or exc}.",
                key=key,
            ) from exc
        if stat.S_ISLNK(lst.st_mode):
            try:
                st = os.stat(cur_s)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EPERM):
                    continue
                if exc.errno in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
                    raise ConfigError(
                        "UNSAFE_PATH",
                        f"{kind} contains an unusable symlink component ({exc.strerror or exc}): {cur_s}",
                        key=key,
                    ) from exc
                if exc.errno == errno.ENAMETOOLONG:
                    raise ConfigError(
                        "BIND_PATH_UNCREATABLE",
                        f"{kind} exceeds filesystem path or component length limit at symlink target: {cur_s}",
                        key=key,
                    ) from exc
                raise ConfigError(
                    "BIND_PATH_UNCREATABLE",
                    f"Cannot inspect symlink target for {kind.lower()} component {cur_s}: {exc.strerror or exc}.",
                    key=key,
                ) from exc
            if not stat.S_ISDIR(st.st_mode):
                raise ConfigError("INVALID_VALUE", f"{kind} component is not a directory: {cur_s}", key=key)
        elif not stat.S_ISDIR(lst.st_mode):
            raise ConfigError("INVALID_VALUE", f"{kind} component is not a directory: {cur_s}", key=key)


def owner_marker_path(host_path, role):
    """Compute canonical sibling ownership marker path strictly outside the bind directory."""
    if role not in schema.BIND_ROLES:
        raise ConfigError("INVALID_VALUE", "Unknown bind role.", key=role)
    _validate_safe_text(host_path, key=role, message="expected a valid bind path")
    real = _canonical_physical_path(host_path)
    digest = hashlib.sha256(real.encode("utf-8")).hexdigest()[:12]
    parent = os.path.dirname(real)
    if parent == real:
        raise ConfigError("MARKER_INSIDE_BIND", "Owner markers stay outside the bind directory.", key=role)
    marker = os.path.join(parent, f".mega2-owner-{role}-{digest}.json")
    if _paths_overlap(marker, real):
        raise ConfigError("MARKER_INSIDE_BIND", "Owner markers stay outside the bind directory.", key=role)
    return marker


def _paths_overlap(left, right):
    l_raw = os.path.normpath(left)
    r_raw = os.path.normpath(right)
    if l_raw == r_raw or l_raw.startswith(r_raw + os.sep) or r_raw.startswith(l_raw + os.sep):
        return True
    l_key = _compare_path_key(l_raw)
    r_key = _compare_path_key(r_raw)
    return (
        l_key == r_key
        or l_key.startswith(r_key + os.sep)
        or r_key.startswith(l_key + os.sep)
    )


def _resolve_bind_path(host_path, role):
    _validate_safe_text(host_path, key=role, message="expected a valid bind path")
    expanded = schema._expand_user_path(host_path)
    schema._reject_control(role, expanded)
    schema._validate_utf8_string(role, expanded)
    absp = schema._safe_abspath(expanded, key=role)
    _check_prefix_components(absp, role, "Bind path")
    _validate_fs_path_limits(absp, role, "Bind path")
    real = _canonical_physical_path(absp)
    schema._reject_control(role, real)
    schema._validate_utf8_string(role, real)
    _validate_fs_path_limits(real, role, "Bind path")
    if real in ("/", "//"):
        raise ConfigError("MARKER_INSIDE_BIND", "Bind path cannot be filesystem root.", key=role)
    if os.path.exists(real) and not os.path.isdir(real):
        raise ConfigError("INVALID_VALUE", "Bind path must be a directory.", key=role)
    return real


def _nearest_existing_ancestor(path_obj):
    probe = Path(path_obj)
    while not os.path.exists(str(probe)) and probe != probe.parent:
        probe = probe.parent
    return probe


def _validate_authority_root(authority_root):
    """Allow symlinked deploy_dir while keeping secrets/<project>/.mega2-scope.json symlink-free."""
    raw = _validate_safe_text(
        str(authority_root),
        key="deployment.deploy_dir",
        message="expected a valid authority root",
    )
    expanded = schema._expand_user_path(raw)
    schema._reject_control("deployment.deploy_dir", expanded)
    schema._validate_utf8_string("deployment.deploy_dir", expanded)
    absp = Path(schema._safe_abspath(expanded, key="deployment.deploy_dir"))
    if str(absp) in ("/", "//"):
        raise ConfigError("INVALID_VALUE", "the filesystem root is not accepted", key="deployment.deploy_dir")

    authority_files = (
        ".mega2-scope.json",
        _ATOMIC_TMP_SAMPLE,
        "scope-labels.yml",
        "deploy-local.compose.yml",
        "gateway.json",
        "test-account.json",
        "install.lock",
        ".m2w.999999999",
    )

    if _is_secrets_dir_name(str(absp.parent)):
        dep_root = absp.parent.parent
        _check_prefix_components(str(dep_root), "deployment.deploy_dir", "Deployment directory")
        _check_prefix_components(str(absp), "deployment.deploy_dir", "Authority root")
        _validate_fs_path_limits(
            str(absp),
            "deployment.deploy_dir",
            "Authority root",
            check_child_files=authority_files,
        )
        dep_phys = Path(_canonical_physical_path(str(dep_root)))
        _validate_fs_path_limits(
            str(dep_phys),
            "deployment.deploy_dir",
            "Deployment directory",
            check_child_files=(".m2w.999999999",),
        )
        secrets_dir = dep_phys / absp.parent.name
        secrets_str = str(secrets_dir)
        if os.path.islink(secrets_str):
            raise ConfigError("UNSAFE_PATH", "Refusing to access secrets directory through a symlink.")
        if os.path.exists(secrets_str) and not os.path.isdir(secrets_str):
            raise ConfigError("INVALID_VALUE", "Secrets path must be a directory.", key="deployment.deploy_dir")
        auth_dir = secrets_dir / absp.name
        auth_str = str(auth_dir)
        if os.path.islink(auth_str):
            raise ConfigError("UNSAFE_PATH", "Refusing to access authority directory through a symlink.")
        if os.path.exists(auth_str) and not os.path.isdir(auth_str):
            raise ConfigError("INVALID_VALUE", "Authority root must be a directory.", key="deployment.deploy_dir")
        scope_file = auth_dir / ".mega2-scope.json"
        scope_str = str(scope_file)
        if os.path.islink(scope_str):
            raise ConfigError("UNSAFE_PATH", "Refusing to access scope evidence through a symlink.")
        if os.path.exists(scope_str) and os.path.isdir(scope_str):
            raise ConfigError("INVALID_VALUE", "Scope path cannot be a directory.", key="deployment.deploy_dir")
        auth_phys = Path(_canonical_physical_path(auth_str))
        _validate_fs_path_limits(
            str(auth_phys),
            "deployment.deploy_dir",
            "Authority root",
            check_child_files=authority_files,
        )
        return auth_dir, auth_phys, scope_file, True

    _check_prefix_components(str(absp), "deployment.deploy_dir", "Authority root")
    _validate_fs_path_limits(
        str(absp),
        "deployment.deploy_dir",
        "Authority root",
        check_child_files=authority_files,
    )
    checked = schema._assert_no_symlink_path(absp)
    checked_str = str(checked)
    if os.path.exists(checked_str) and not os.path.isdir(checked_str):
        raise ConfigError("INVALID_VALUE", "Authority root must be a directory.", key="deployment.deploy_dir")
    scope_target = schema._assert_no_symlink_path(checked / ".mega2-scope.json")
    scope_target_str = str(scope_target)
    if os.path.exists(scope_target_str) and os.path.isdir(scope_target_str):
        raise ConfigError("INVALID_VALUE", "Scope path cannot be a directory.", key="deployment.deploy_dir")
    auth_phys = Path(_canonical_physical_path(checked_str))
    _validate_fs_path_limits(
        str(auth_phys),
        "deployment.deploy_dir",
        "Authority root",
        check_child_files=authority_files,
    )
    return checked, auth_phys, scope_target, False


def _validate_pending_compose_file(pending_compose_file):
    raw = _validate_safe_text(
        str(pending_compose_file),
        key="deployment.deploy_dir",
        message="expected a valid compose file destination",
    )
    expanded = schema._expand_user_path(raw)
    schema._reject_control("deployment.deploy_dir", expanded)
    schema._validate_utf8_string("deployment.deploy_dir", expanded)
    absp = schema._safe_abspath(expanded, key="deployment.deploy_dir")
    parent_absp = os.path.dirname(absp)
    _check_prefix_components(parent_absp, "deployment.deploy_dir", "Compose destination")
    try:
        lst = os.lstat(absp)
    except OSError as exc:
        if exc.errno == errno.ENAMETOOLONG:
            raise ConfigError(
                "BIND_PATH_UNCREATABLE",
                f"Compose destination exceeds filesystem path or component length limit: {absp}",
                key="deployment.deploy_dir",
            ) from exc
        if exc.errno == errno.ELOOP:
            raise ConfigError(
                "UNSAFE_PATH",
                f"Compose destination is an unusable symlink: {absp}",
                key="deployment.deploy_dir",
            ) from exc
        if exc.errno == errno.ENOTDIR:
            raise ConfigError(
                "INVALID_VALUE",
                f"Compose destination parent is not a directory: {absp}",
                key="deployment.deploy_dir",
            ) from exc
        if exc.errno != errno.ENOENT:
            raise ConfigError(
                "BIND_PATH_UNCREATABLE",
                f"Cannot inspect Compose destination {absp}: {exc.strerror or exc}.",
                key="deployment.deploy_dir",
            ) from exc
    else:
        if stat.S_ISLNK(lst.st_mode):
            raise ConfigError("UNSAFE_PATH", f"Refusing to write Compose file through a symlink: {absp}", key="deployment.deploy_dir")
        if stat.S_ISDIR(lst.st_mode):
            raise ConfigError("INVALID_VALUE", f"Compose destination cannot be a directory: {absp}", key="deployment.deploy_dir")
    _validate_fs_path_limits(
        absp,
        "deployment.deploy_dir",
        "Compose destination",
        check_parent_files=(".m2w.999999999",),
    )
    phys = _canonical_physical_path(absp)
    _validate_fs_path_limits(
        phys,
        "deployment.deploy_dir",
        "Compose destination",
        check_parent_files=(".m2w.999999999",),
    )
    return phys


def _open_regular_json_no_follow(path_str, err_code, key, strict=True):
    if os.path.islink(path_str):
        if not strict:
            return None
        raise ConfigError("UNSAFE_PATH", f"Refusing to access file through a symlink: {path_str}", key=key)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path_str, flags)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return None
        if not strict:
            return None
        raise ConfigError(err_code, f"Cannot inspect existing evidence file {path_str}.", key=key) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            if not strict:
                return None
            raise ConfigError("INVALID_VALUE", f"Existing evidence path is not a regular file: {path_str}", key=key)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(MAX_EVIDENCE_BYTES + 1)
        if len(raw) > MAX_EVIDENCE_BYTES:
            if not strict:
                return None
            raise ConfigError(
                err_code,
                f"Existing evidence file exceeds size limit: {path_str}. Inspect or remove stale evidence if corrupted.",
                key=key,
            )
        doc = json.loads(raw.decode("utf-8"))
    except ConfigError:
        if not strict:
            return None
        raise
    except Exception as exc:
        if not strict:
            return None
        raise ConfigError(err_code, f"Existing evidence file is unreadable or invalid: {path_str}", key=key) from exc
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(doc, dict):
        if not strict:
            return None
        raise ConfigError(err_code, f"Existing evidence file is invalid: {path_str}", key=key)
    return doc


def _validate_evidence_path(raw_val, source_file, field_name, key):
    if not isinstance(raw_val, str) or not raw_val or not os.path.isabs(raw_val):
        raise ConfigError(
            "BIND_OWNERSHIP_CONFLICT",
            f"Existing scope evidence {source_file} has invalid {field_name}.",
            key=key,
        )
    try:
        schema._reject_control(key, raw_val)
        schema._validate_utf8_string(key, raw_val)
        phys = _canonical_physical_path(raw_val)
    except (ConfigError, OSError, ValueError) as exc:
        raise ConfigError(
            "BIND_OWNERSHIP_CONFLICT",
            f"Existing scope evidence {source_file} has invalid {field_name}.",
            key=key,
        ) from exc
    if phys in ("/", "//"):
        raise ConfigError(
            "BIND_OWNERSHIP_CONFLICT",
            f"Existing scope evidence {source_file} has invalid root path for {field_name}.",
            key=key,
        )
    return phys


def _valid_int_id(val):
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


try:
    import ctypes
except ImportError:  # Python built without libffi falls back to dev/ino.
    ctypes = None


_LIBC_READY = False
_LIBC = None
if sys.platform == "darwin":
    _DARWIN_ATTR_CRTIME = struct.pack("=HHIIIII", 5, 0, 0x00000200, 0, 0, 0, 0)
    _DARWIN_ATTR_VOL_UUID = struct.pack("=HHIIIII", 5, 0, 0, 0x80000000 | 0x00040000, 0, 0, 0)


def _get_libc():
    global _LIBC_READY, _LIBC
    if _LIBC_READY:
        return _LIBC
    _LIBC_READY = True
    if ctypes is None:
        return None
    try:
        if sys.platform == "darwin":
            libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
            libc.getattrlist.argtypes = [
                ctypes.c_char_p,
                ctypes.c_char_p,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_uint,
            ]
            libc.getattrlist.restype = ctypes.c_int
            _LIBC = libc
        elif sys.platform.startswith("linux"):
            _LIBC = ctypes.CDLL(None, use_errno=True)
    except OSError:
        _LIBC = None
    return _LIBC


def _birth_ns(path_str):
    """Return directory creation time in nanoseconds (preserved by rename), or None if unavailable."""
    if not path_str or "\x00" in path_str:
        return None
    try:
        libc = _get_libc()
        if sys.platform == "darwin":
            if libc is not None:
                buf = ctypes.create_string_buffer(64)
                rc = libc.getattrlist(os.fsencode(path_str), _DARWIN_ATTR_CRTIME, buf, len(buf), 1)
                if rc == 0:
                    length = struct.unpack("<I", buf.raw[:4])[0]
                    if length >= 20:
                        sec, nsec = struct.unpack("<qq", buf.raw[4:20])
                        if sec >= 0 and nsec >= 0:
                            return sec * 1_000_000_000 + nsec
            # Fallback for macOS Python builds without ctypes/libffi.
            st = os.lstat(path_str)
            bt = getattr(st, "st_birthtime", None)
            if isinstance(bt, (int, float)) and bt >= 0:
                return int(round(bt * 1_000_000)) * 1000
            return None
        if sys.platform.startswith("linux") and libc is not None:
            buf = ctypes.create_string_buffer(256)
            rc = libc.statx(-100, os.fsencode(path_str), 0x100, 0x800, buf)
            if rc != 0:
                return None
            mask = int.from_bytes(buf.raw[0:4], sys.byteorder)
            if (mask & 0x800) == 0:
                return None
            sec = int.from_bytes(buf.raw[80:88], sys.byteorder, signed=True)
            nsec = int.from_bytes(buf.raw[88:92], sys.byteorder)
            return sec * 1_000_000_000 + nsec if (sec >= 0 and nsec >= 0) else None
    except (AttributeError, OSError, ValueError):
        return None
    return None


def _linux_block_uuid(path_str, by_uuid_dir="/dev/disk/by-uuid"):
    if not by_uuid_dir or not os.path.isdir(by_uuid_dir):
        return None
    try:
        target_dev = os.stat(path_str).st_dev
        with os.scandir(by_uuid_dir) as it:
            for entry in it:
                if not entry.name or entry.name.startswith(".") or "\x00" in entry.name:
                    continue
                try:
                    if os.stat(entry.path).st_rdev == target_dev:
                        return f"uuid:{entry.name.lower()}"
                except OSError:
                    continue
    except OSError:
        return None
    return None


def _parse_linux_statfs_id(f_type, v0, v1):
    # Omit volatile device-derived f_fsid on XFS (0x58465342) and F2FS (0xF2F52010).
    if f_type in (0x58465342, 0xF2F52010):
        return None
    if (v0, v1) != (0, 0):
        return f"fsid:{v0:08x}{v1:08x}"
    return None


_DARWIN_DEV_UUID_CACHE = {}


def _darwin_diskutil_vol_uuid(path_str):
    """Fallback persistent volume UUID lookup on macOS when ctypes/getattrlist is unavailable."""
    try:
        import plistlib  # imported lazily; pyexpat may be unavailable on stripped Python builds

        cur = os.path.realpath(path_str)
        target_dev = os.stat(cur).st_dev
        cache_key = (target_dev, Path(cur).parts[:3])
        cached = _DARWIN_DEV_UUID_CACHE.get(cache_key)
        if cached is not None:
            c_mp, c_ino, c_bt, c_val = cached
            try:
                c_st = os.stat(c_mp)
            except OSError:
                c_st = None
            if (
                c_st is not None
                and c_st.st_dev == target_dev
                and int(c_st.st_ino) == c_ino
                and getattr(c_st, "st_birthtime", None) == c_bt
            ):
                return c_val
        df_proc = subprocess.run(
            ["/bin/df", "-P", cur],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            check=False,
        )
        if df_proc.returncode != 0 or not df_proc.stdout:
            return None
        df_lines = [ln for ln in df_proc.stdout.splitlines() if ln.strip()]
        if not df_lines:
            return None
        m = re.search(r"\s+\d+\s+\d+\s+\d+\s+\d+%\s+(/.*)$", df_lines[-1])
        mp = m.group(1).strip() if m else "/"
        mp_st = os.stat(mp)
        proc = subprocess.run(
            ["/usr/sbin/diskutil", "info", "-plist", mp],
            capture_output=True,
            timeout=5,
            check=False,
        )
        val = None
        if proc.returncode == 0 and proc.stdout:
            info = plistlib.loads(proc.stdout)
            raw_u = info.get("VolumeUUID") or info.get("FilesystemUUID")
            if isinstance(raw_u, str) and raw_u:
                val = f"vol:{str(uuid.UUID(raw_u)).lower()}"
        _DARWIN_DEV_UUID_CACHE[(mp_st.st_dev, Path(cur).parts[:3])] = (
            mp,
            int(mp_st.st_ino),
            getattr(mp_st, "st_birthtime", None),
            val,
        )
        return val
    except Exception:
        return None


def _fs_id(path_str):
    """Return stable filesystem identifier across remounts when supported by OS, else None."""
    if not path_str or "\x00" in path_str:
        return None
    try:
        if sys.platform == "darwin":
            libc = _get_libc()
            if libc is not None:
                buf = ctypes.create_string_buffer(64)
                rc = libc.getattrlist(os.fsencode(path_str), _DARWIN_ATTR_VOL_UUID, buf, len(buf), 1)
                if rc == 0:
                    length = struct.unpack("<I", buf.raw[:4])[0]
                    if length >= 20:
                        raw_uuid = buf.raw[4:20]
                        if any(raw_uuid):
                            return f"vol:{str(uuid.UUID(bytes=raw_uuid)).lower()}"
            return _darwin_diskutil_vol_uuid(path_str)
        if sys.platform.startswith("linux"):
            blk_uuid = _linux_block_uuid(path_str)
            if blk_uuid is not None:
                return blk_uuid
            libc = _get_libc()
            if libc is not None and ctypes.sizeof(ctypes.c_long) == 8:
                buf = ctypes.create_string_buffer(256)
                rc = libc.statfs(os.fsencode(path_str), buf)
                if rc != 0:
                    return None
                f_type = struct.unpack("=q", buf.raw[0:8])[0]
                v0, v1 = struct.unpack("=II", buf.raw[56:64])
                return _parse_linux_statfs_id(f_type, v0, v1)
    except (AttributeError, OSError, ValueError):
        return None
    return None


def _is_persistent_fs_id(val):
    return isinstance(val, str) and (val.startswith("vol:") or val.startswith("uuid:"))


def _same_fs(rec_dev, rec_fs_id, cand_dev, cand_fs_id):
    if isinstance(rec_fs_id, str) and rec_fs_id and isinstance(cand_fs_id, str) and cand_fs_id:
        return rec_fs_id == cand_fs_id
    return _valid_int_id(rec_dev) and rec_dev == cand_dev


def _same_birth(rec_birth, cand_birth):
    if _valid_int_id(rec_birth) and _valid_int_id(cand_birth):
        if rec_birth == cand_birth:
            return True
        if (
            sys.platform == "darwin"
            and (rec_birth % 1000 == 0 or cand_birth % 1000 == 0)
            and abs(rec_birth - cand_birth) <= 1000
        ):
            return True
        return False
    return True


def _same_place(rec_ino, rec_birth, cand_ino, cand_birth, rec_fs_id=None, cand_fs_id=None):
    """Continuity at the same recorded path (checks persistent vol/uuid when both exist; allows backdated Darwin crtime)."""
    if not _valid_int_id(rec_ino) or rec_ino != cand_ino:
        return False
    if _is_persistent_fs_id(rec_fs_id) and _is_persistent_fs_id(cand_fs_id) and rec_fs_id != cand_fs_id:
        return False
    if _same_birth(rec_birth, cand_birth):
        return True
    return sys.platform == "darwin" and _valid_int_id(rec_birth) and _valid_int_id(cand_birth) and cand_birth < rec_birth


def _same_object_fs(rec_dev, rec_fs_id, rec_birth, cand_dev, cand_fs_id, cand_birth):
    """Identity across moved directories: prefer (birth[, vol/uuid]); allow backdated Darwin same-vol/dev."""
    both_persistent = _is_persistent_fs_id(rec_fs_id) and _is_persistent_fs_id(cand_fs_id)
    if _valid_int_id(rec_birth) and _valid_int_id(cand_birth):
        if both_persistent and rec_fs_id != cand_fs_id:
            return False
        if _same_birth(rec_birth, cand_birth):
            return True
        if (
            sys.platform == "darwin"
            and cand_birth < rec_birth
            and (
                (both_persistent and rec_fs_id == cand_fs_id)
                or (not both_persistent and _same_fs(rec_dev, rec_fs_id, cand_dev, cand_fs_id))
            )
        ):
            return True
        return False
    return _same_fs(rec_dev, rec_fs_id, cand_dev, cand_fs_id)


def _validate_bind_records(records_raw, scope_file, key, field_label):
    if not isinstance(records_raw, list):
        raise ConfigError(
            "BIND_OWNERSHIP_CONFLICT",
            f"Existing scope evidence {scope_file} has invalid {field_label} metadata.",
            key=key,
        )
    validated = []
    for rec in records_raw:
        if not isinstance(rec, dict):
            raise ConfigError(
                "BIND_OWNERSHIP_CONFLICT",
                f"Existing scope evidence {scope_file} has invalid bind entry.",
                key=key,
            )
        if rec.get("role") not in schema.BIND_ROLES:
            raise ConfigError(
                "BIND_OWNERSHIP_CONFLICT",
                f"Existing scope evidence {scope_file} has invalid bind role metadata.",
                key=key,
            )
        if not _valid_int_id(rec.get("dev")) or not _valid_int_id(rec.get("ino")):
            raise ConfigError(
                "BIND_OWNERSHIP_CONFLICT",
                f"Existing scope evidence {scope_file} is missing valid dev/ino metadata.",
                key=key,
            )
        if "birth" in rec and rec["birth"] is not None and not _valid_int_id(rec["birth"]):
            raise ConfigError(
                "BIND_OWNERSHIP_CONFLICT",
                f"Existing scope evidence {scope_file} has invalid birth metadata.",
                key=key,
            )
        if "fs_id" in rec and rec["fs_id"] is not None:
            fs_val = rec["fs_id"]
            if not isinstance(fs_val, str) or not fs_val or "\x00" in fs_val:
                raise ConfigError(
                    "BIND_OWNERSHIP_CONFLICT",
                    f"Existing scope evidence {scope_file} has invalid fs_id metadata.",
                    key=key,
                )
        if "identity_only" in rec and rec["identity_only"] is not None and not isinstance(rec["identity_only"], bool):
            raise ConfigError(
                "BIND_OWNERSHIP_CONFLICT",
                f"Existing scope evidence {scope_file} has invalid identity_only metadata.",
                key=key,
            )
        rec_real = _validate_evidence_path(rec.get("realpath"), scope_file, "bind realpath", key)
        validated.append((rec, rec_real))
    return validated


def _validate_scope_doc(doc, scope_file, key):
    if not isinstance(doc, dict):
        raise ConfigError("BIND_OWNERSHIP_CONFLICT", f"Existing scope evidence {scope_file} is invalid.", key=key)
    for req in ("authority_schema", "project", "authority_root", "binds"):
        if req not in doc:
            raise ConfigError(
                "BIND_OWNERSHIP_CONFLICT",
                f"Existing scope evidence {scope_file} is missing required field {req!r}.",
                key=key,
            )
    schema_ver = doc["authority_schema"]
    if isinstance(schema_ver, bool) or schema_ver != schema.AUTHORITY_SCHEMA:
        raise ConfigError(
            "BIND_OWNERSHIP_CONFLICT",
            f"Existing scope evidence {scope_file} has unsupported authority_schema metadata.",
            key=key,
        )
    proj = doc["project"]
    if not isinstance(proj, str) or not proj:
        raise ConfigError(
            "BIND_OWNERSHIP_CONFLICT",
            f"Existing scope evidence {scope_file} has invalid project metadata.",
            key=key,
        )
    auth_phys = _validate_evidence_path(doc["authority_root"], scope_file, "authority_root", key)
    validated_binds = _validate_bind_records(doc["binds"], scope_file, key, "binds")
    if "retained_binds" in doc and doc["retained_binds"] is not None:
        validated_binds.extend(_validate_bind_records(doc["retained_binds"], scope_file, key, "retained_binds"))
    return proj, auth_phys, validated_binds


def _is_record_moved_away(rec_real, rec_ino, rec_birth=None, rec_fs_id=None):
    """Return True when recorded path no longer resolves to the recorded (ino, persistent vol/uuid, birth)."""
    if not rec_real or "\x00" in rec_real or not _valid_int_id(rec_ino):
        return True
    try:
        orig_st = os.stat(rec_real)
    except (OSError, ValueError):
        return True
    if int(orig_st.st_ino) != rec_ino:
        return True
    orig_fs_id = _fs_id(rec_real)
    if _is_persistent_fs_id(rec_fs_id) and _is_persistent_fs_id(orig_fs_id) and rec_fs_id != orig_fs_id:
        return True
    return not _same_birth(rec_birth, _birth_ns(rec_real))


def _record_matches_live_dir(rec_real, rec_dev, rec_ino, cand_dir, cand_ident, rec_fs_id=None, rec_birth=None):
    """Return (matched, same_path, phys_ok) comparing recorded bind metadata against cand_dir."""
    same_path = bool(rec_real) and _compare_path_key(rec_real) == _compare_path_key(cand_dir)
    if same_path:
        if cand_ident is None:
            return True, True, False
        _cand_dev, cand_ino, cand_fs_id, cand_birth = cand_ident
        phys_ok = _same_place(rec_ino, rec_birth, cand_ino, cand_birth, rec_fs_id=rec_fs_id, cand_fs_id=cand_fs_id)
        return True, True, phys_ok
    if cand_ident is None:
        return False, False, False
    cand_dev, cand_ino, cand_fs_id, cand_birth = cand_ident
    if rec_real and "\x00" not in rec_real:
        try:
            if os.path.exists(rec_real) and os.path.samefile(rec_real, cand_dir):
                phys_ok = _same_place(rec_ino, rec_birth, cand_ino, cand_birth, rec_fs_id=rec_fs_id, cand_fs_id=cand_fs_id)
                return True, False, phys_ok
        except (OSError, ValueError):
            pass
    if (
        _valid_int_id(rec_ino)
        and rec_ino == cand_ino
        and _same_object_fs(rec_dev, rec_fs_id, rec_birth, cand_dev, cand_fs_id, cand_birth)
    ):
        if _is_record_moved_away(rec_real, rec_ino, rec_birth, rec_fs_id):
            return True, False, True
    return False, False, False


def _stat_dir_identity(path_str):
    if not os.path.exists(path_str):
        return None
    try:
        st = os.stat(path_str)
        return (int(st.st_dev), int(st.st_ino), _fs_id(path_str), _birth_ns(path_str))
    except OSError:
        return None


def _collect_strict_ancestors(path_str):
    ancestors = []
    anc = os.path.dirname(path_str)
    while anc and anc != "/":
        ancestors.append((anc, _stat_dir_identity(anc)))
        nxt = os.path.dirname(anc)
        if nxt == anc:
            break
        anc = nxt
    return ancestors


def _assert_marker_matches_owner(doc, marker_path, target_dir, expected_role, clean_project, authority_phys_str, allow_same_owner):
    owner_proj = doc.get("project")
    owner_role = doc.get("role")
    owner_auth = doc.get("authority_root")
    if not allow_same_owner:
        raise ConfigError(
            "MARKER_INSIDE_BIND",
            f"Bind path is nested inside existing {owner_role!r} bind {target_dir} "
            f"(owned by project={owner_proj!r}, authority={owner_auth!r}, marker={marker_path}).",
            key=expected_role,
        )
    owner_auth_phys = ""
    if owner_auth is not None and owner_auth != "":
        owner_auth_phys = _validate_evidence_path(owner_auth, marker_path, "authority_root", expected_role)
    doc_real = ""
    if doc.get("realpath") is not None and doc.get("realpath") != "":
        doc_real = _validate_evidence_path(doc.get("realpath"), marker_path, "realpath", expected_role)
    same_owner_meta = (
        owner_proj == clean_project
        and _compare_path_key(owner_auth_phys) == _compare_path_key(authority_phys_str)
        and owner_role == expected_role
    )
    same_location = True
    if doc_real and _compare_path_key(doc_real) != _compare_path_key(target_dir):
        if os.path.lexists(doc_real):
            try:
                same_location = os.path.exists(doc_real) and os.path.exists(target_dir) and os.path.samefile(doc_real, target_dir)
            except OSError:
                same_location = False
        else:
            same_location = same_owner_meta
    if not same_owner_meta or not same_location:
        raise ConfigError(
            "BIND_OWNERSHIP_CONFLICT",
            f"Bind directory {target_dir} for {expected_role} is already owned by "
            f"project={owner_proj!r}, role={owner_role!r}, authority={owner_auth!r} (marker={marker_path}). "
            "Use that owning project or remove stale ownership evidence if the directory was intentionally reassigned.",
            key=expected_role,
        )


def _check_dir_markers(target_dir, expected_role, clean_project, authority_phys_str, *, allow_same_owner):
    parent = os.path.dirname(target_dir)
    if parent == target_dir:
        return False, False, []
    digest = hashlib.sha256(target_dir.encode("utf-8")).hexdigest()[:12]
    physical_owned = False
    identity_conflict = False
    conflict_evidence = []
    target_ident = _stat_dir_identity(target_dir)

    # 1. Direct deterministic open across all four BIND_ROLES (fails closed even under chmod 0333 parent).
    checked_keys = set()
    for cand_role in schema.BIND_ROLES:
        cand_path = os.path.join(parent, f".mega2-owner-{cand_role}-{digest}.json")
        checked_keys.add(_compare_path_key(cand_path))
        doc = _open_regular_json_no_follow(cand_path, "BIND_OWNERSHIP_CONFLICT", expected_role, strict=True)
        if doc is not None:
            _assert_marker_matches_owner(
                doc, cand_path, target_dir, expected_role, clean_project, authority_phys_str, allow_same_owner
            )
            doc_real = doc.get("realpath")
            if isinstance(doc_real, str) and doc_real and "\x00" not in doc_real:
                matched, _same_path, phys_ok = _record_matches_live_dir(
                    doc_real,
                    doc.get("dev"),
                    doc.get("ino"),
                    target_dir,
                    target_ident,
                    rec_fs_id=doc.get("fs_id"),
                    rec_birth=doc.get("birth"),
                )
            else:
                matched, phys_ok = False, False
            if matched and phys_ok:
                physical_owned = True
            else:
                identity_conflict = True
                conflict_evidence.append(cand_path)

    # 2. Secondary (fs_id/dev, ino, birth) / samefile identity scan if parent is listable; skips unrelated unreadable files.
    if target_ident is not None:
        try:
            entries = list(os.scandir(parent))
        except OSError:
            entries = []
        parent_ci = None
        for entry in entries:
            ename = entry.name
            if not (ename.startswith(".mega2-owner-") and ename.endswith(".json")):
                folded = _fold_case_name(ename)
                if not (folded.startswith(".mega2-owner-") and folded.endswith(".json")):
                    continue
                if parent_ci is None:
                    parent_ci = _is_case_insensitive_dir(parent)
                if not parent_ci:
                    continue
            if _compare_path_key(entry.path) in checked_keys:
                continue
            doc = _open_regular_json_no_follow(entry.path, "BIND_OWNERSHIP_CONFLICT", expected_role, strict=False)
            if doc is None:
                continue
            doc_real = doc.get("realpath")
            doc_real_str = doc_real if (isinstance(doc_real, str) and "\x00" not in doc_real) else ""
            matched, _same_path, phys_ok = _record_matches_live_dir(
                doc_real_str,
                doc.get("dev"),
                doc.get("ino"),
                target_dir,
                target_ident,
                rec_fs_id=doc.get("fs_id"),
                rec_birth=doc.get("birth"),
            )
            if matched:
                _assert_marker_matches_owner(
                    doc, entry.path, target_dir, expected_role, clean_project, authority_phys_str, allow_same_owner
                )
                if phys_ok:
                    physical_owned = True
                else:
                    identity_conflict = True
                    conflict_evidence.append(entry.path)
    return physical_owned, identity_conflict, conflict_evidence


def _decode_yaml_scalar(raw_val):
    val = raw_val.strip()
    if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
        try:
            val = json.loads(val)
        except Exception:
            val = val[1:-1]
    elif len(val) >= 2 and val.startswith("'") and val.endswith("'"):
        val = val[1:-1].replace("''", "'")
    return val.replace("$$", "$") if isinstance(val, str) else ""


def _override_has_bind(override_path, role, target_dir):
    """Return True if pre-existing deploy-local.compose.yml already binds target_dir to role."""
    path_str = str(override_path)
    if os.path.islink(path_str):
        return False
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path_str, flags)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            text = handle.read(262144).decode("utf-8", errors="replace")
    except OSError:
        return False
    finally:
        if fd >= 0:
            os.close(fd)

    candidates = []
    in_services = False
    in_role = False
    in_volumes = False
    cur_type = None
    cur_src = None

    def flush_item():
        nonlocal cur_type, cur_src
        if cur_src and (cur_type is None or cur_type == "bind"):
            candidates.append(cur_src)
        cur_type = None
        cur_src = None

    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0:
            flush_item()
            in_services = stripped == "services:" or stripped.startswith("services:")
            in_role = False
            in_volumes = False
            continue
        if not in_services:
            continue
        if indent == 2:
            flush_item()
            key_part = stripped.split("#", 1)[0].strip()
            in_role = key_part == f"{role}:" or key_part in (f'"{role}":', f"'{role}':")
            in_volumes = False
            continue
        if not in_role:
            continue
        if indent == 4:
            flush_item()
            in_volumes = stripped.startswith("volumes:")
            continue
        if not in_volumes:
            continue
        if stripped.startswith("- ") or stripped == "-":
            flush_item()
            rest = stripped[2:].strip() if stripped.startswith("- ") else ""
            if rest.startswith("type:"):
                cur_type = _decode_yaml_scalar(rest.split(":", 1)[1])
            elif rest.startswith("source:"):
                cur_src = _decode_yaml_scalar(rest.split(":", 1)[1])
            elif rest:
                decoded = _decode_yaml_scalar(rest)
                host_part, sep, rest_part = decoded.partition(":/")
                if sep and host_part.startswith("/"):
                    candidates.append(host_part)
        elif stripped.startswith("type:"):
            cur_type = _decode_yaml_scalar(stripped.split(":", 1)[1])
        elif stripped.startswith("source:"):
            cur_src = _decode_yaml_scalar(stripped.split(":", 1)[1])
    flush_item()

    target_key = _compare_path_key(target_dir)
    for cand in candidates:
        if not isinstance(cand, str) or not os.path.isabs(cand):
            continue
        try:
            schema._reject_control(role, cand)
            schema._validate_utf8_string(role, cand)
            cand_phys = _canonical_physical_path(cand)
        except (ConfigError, OSError, ValueError):
            continue
        if _compare_path_key(cand_phys) == target_key:
            return True
        if os.path.exists(cand_phys) and os.path.exists(target_dir):
            try:
                if os.path.samefile(cand_phys, target_dir):
                    return True
            except OSError:
                pass
    return False


def _own_scope_bind_status(validated_own_binds, role, target_dir):
    target_ident = _stat_dir_identity(target_dir)
    conflict = False
    for rec, rec_real in validated_own_binds:
        if rec.get("role") != role:
            continue
        matched, _same_path, phys_ok = _record_matches_live_dir(
            rec_real,
            rec["dev"],
            rec["ino"],
            target_dir,
            target_ident,
            rec_fs_id=rec.get("fs_id"),
            rec_birth=rec.get("birth"),
        )
        if matched:
            if phys_ok:
                return True, False
            conflict = conflict or not rec.get("identity_only")
    return False, conflict


def _merge_moved_inos(dst, src):
    for ino, items in src.items():
        dst.setdefault(ino, []).extend(items)


def _check_recorded_binds(
    records,
    owner_project,
    scope_file,
    req_role,
    target_dir,
    target_ident,
    ancestors,
    marker_path=None,
    cross_role_only=False,
    requested_role_paths=None,
    newly_created_roles=None,
):
    """Check candidate path & ancestors against validated scope records; return {ino: [metadata]} for moved/historical records."""
    moved_inos = {}
    for rec, rec_real in records:
        rec_role = rec.get("role")
        rec_fs_id = rec.get("fs_id")
        rec_birth = rec.get("birth")
        identity_only = bool(rec.get("identity_only"))
        same_role_requested_in_place = bool(
            cross_role_only
            and requested_role_paths is not None
            and rec_role in requested_role_paths
            and requested_role_paths[rec_role] == _compare_path_key(rec_real)
        )
        allow_absent_birth_reinstall = bool(
            same_role_requested_in_place
            and newly_created_roles is not None
            and req_role in newly_created_roles
            and not (_valid_int_id(rec_birth) and target_ident is not None and _valid_int_id(target_ident[3]))
        )
        if cross_role_only and rec_role == req_role:
            same_path_key = _compare_path_key(target_dir) == _compare_path_key(rec_real)
            if not same_path_key:
                if (not identity_only) and (
                    _paths_overlap(target_dir, rec_real) or (marker_path and _paths_overlap(marker_path, rec_real))
                ):
                    raise ConfigError(
                        "MARKER_INSIDE_BIND",
                        f"Bind directory {target_dir} for {req_role} overlaps recorded {rec_role!r} "
                        f"bind {rec_real} owned by project={owner_project!r} (scope={scope_file}). "
                        "Use the previously recorded directory or remove stale ownership evidence if intentionally reassigned.",
                        key=req_role,
                    )
            for anc, anc_ident in ancestors:
                if anc_ident is not None:
                    m_anc, _sp_anc, p_anc = _record_matches_live_dir(
                        rec_real,
                        rec["dev"],
                        rec["ino"],
                        anc,
                        anc_ident,
                        rec_fs_id=rec_fs_id,
                        rec_birth=rec_birth,
                    )
                    if m_anc and p_anc:
                        raise ConfigError(
                            "MARKER_INSIDE_BIND",
                            f"Bind directory {target_dir} for {req_role} is nested inside moved {rec_role!r} "
                            f"bind {anc} (recorded at {rec_real}, owned by project={owner_project!r}, scope={scope_file}). "
                            "Use the previously recorded directory or remove stale ownership evidence if intentionally reassigned.",
                            key=req_role,
                        )
            same_live_target = False
            if target_ident is not None:
                m_self, _sp_self, p_self = _record_matches_live_dir(
                    rec_real,
                    rec["dev"],
                    rec["ino"],
                    target_dir,
                    target_ident,
                    rec_fs_id=rec_fs_id,
                    rec_birth=rec_birth,
                )
                same_live_target = bool(m_self and p_self)
            if (not same_live_target) and (
                identity_only or _is_record_moved_away(rec_real, rec["ino"], rec_birth, rec_fs_id)
            ):
                moved_inos.setdefault(int(rec["ino"]), []).append(
                    (owner_project, rec_role, rec_real, str(scope_file), rec["dev"], rec_fs_id, rec_birth)
                )
            continue

        if (not identity_only) and (
            _paths_overlap(target_dir, rec_real) or (marker_path and _paths_overlap(marker_path, rec_real))
        ):
            is_exact = _compare_path_key(target_dir) == _compare_path_key(rec_real)
            code = "BIND_OWNERSHIP_CONFLICT" if (is_exact and req_role != "deployment.deploy_dir") else "MARKER_INSIDE_BIND"
            raise ConfigError(
                code,
                f"Bind directory {target_dir} for {req_role} conflicts with recorded {rec_role!r} "
                f"bind {rec_real} owned by project={owner_project!r} (scope={scope_file}). "
                "Use that owning project or remove stale ownership evidence if the directory was intentionally reassigned.",
                key=req_role,
            )
        if (not allow_absent_birth_reinstall) and target_ident is not None:
            m_tgt, _sp_tgt, p_tgt = _record_matches_live_dir(
                rec_real,
                rec["dev"],
                rec["ino"],
                target_dir,
                target_ident,
                rec_fs_id=rec_fs_id,
                rec_birth=rec_birth,
            )
            if m_tgt and p_tgt:
                code = "MARKER_INSIDE_BIND" if req_role == "deployment.deploy_dir" else "BIND_OWNERSHIP_CONFLICT"
                raise ConfigError(
                    code,
                    f"Bind directory {target_dir} for {req_role} conflicts with moved {rec_role!r} "
                    f"bind (recorded at {rec_real}, owned by project={owner_project!r}, scope={scope_file}). "
                    "Use that owning project or remove stale ownership evidence if the directory was intentionally reassigned.",
                    key=req_role,
                )
        for anc, anc_ident in ancestors:
            if anc_ident is not None:
                m_anc, _sp_anc, p_anc = _record_matches_live_dir(
                    rec_real,
                    rec["dev"],
                    rec["ino"],
                    anc,
                    anc_ident,
                    rec_fs_id=rec_fs_id,
                    rec_birth=rec_birth,
                )
                if m_anc and p_anc:
                    raise ConfigError(
                        "MARKER_INSIDE_BIND",
                        f"Bind directory {target_dir} for {req_role} is nested inside moved {rec_role!r} "
                        f"bind {anc} (recorded at {rec_real}, owned by project={owner_project!r}, scope={scope_file}). "
                        "Use that owning project or remove stale ownership evidence if the directory was intentionally reassigned.",
                        key=req_role,
                    )
        if identity_only or _is_record_moved_away(rec_real, rec["ino"], rec_birth, rec_fs_id):
            moved_inos.setdefault(int(rec["ino"]), []).append(
                (owner_project, rec_role, rec_real, str(scope_file), rec["dev"], rec_fs_id, rec_birth)
            )
    return moved_inos


def _check_descendant_markers(
    target_dir,
    expected_role,
    max_dirs=MAX_DESCENDANT_DIRS,
    fail_on_incomplete=True,
    moved_bind_inos=None,
    identity_conflict_paths=None,
    authority_phys_str=None,
):
    """Detect reverse nesting under target_dir; strict on unowned/replaced targets, full readable scan on owned."""
    if not os.path.isdir(target_dir):
        return
    conflict_hint = ""
    if identity_conflict_paths:
        conflict_hint = (
            " Directory physical identity (inode) changed compared to recorded ownership evidence "
            f"({', '.join(identity_conflict_paths)}), e.g. after replacement or backup restore. "
            "Verify no nested foreign data or markers exist, then remove the stale evidence file(s) before rerunning if intentionally replaced."
        )
    stack = [target_dir]
    visited = 0
    while stack:
        cur = stack.pop()
        visited += 1
        if fail_on_incomplete and visited > max_dirs:
            raise ConfigError(
                "BIND_INSPECTION_INCOMPLETE",
                f"Cannot verify absence of nested ownership evidence inside {target_dir}: "
                f"exceeded directory traversal limit ({max_dirs}).{conflict_hint}",
                key=expected_role,
            )
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                continue
            if not fail_on_incomplete and exc.errno in (errno.EACCES, errno.EPERM):
                continue
            raise ConfigError(
                "BIND_INSPECTION_INCOMPLETE",
                f"Cannot inspect directory {cur} inside proposed bind {target_dir} ({exc.strerror or exc}). "
                f"Ensure the subtree is readable or use an empty dedicated bind directory.{conflict_hint}",
                key=expected_role,
            ) from exc
        cur_ci = None
        for entry in entries:
            name = entry.name
            exact_owner_or_scope = (name.startswith(".mega2-owner-") and name.endswith(".json")) or name == ".mega2-scope.json"
            exact_non_json = name in _NON_JSON_AUTHORITY_EVIDENCE
            is_owner_or_scope = exact_owner_or_scope
            is_non_json_name = exact_non_json
            if not (exact_owner_or_scope or exact_non_json):
                folded = _fold_case_name(name)
                cand_owner_or_scope = (folded.startswith(".mega2-owner-") and folded.endswith(".json")) or folded == ".mega2-scope.json"
                cand_non_json = folded in _NON_JSON_AUTHORITY_EVIDENCE
                if cand_owner_or_scope or cand_non_json:
                    if cur_ci is None:
                        cur_ci = _is_case_insensitive_dir(cur)
                    if cur_ci:
                        is_owner_or_scope = cand_owner_or_scope
                        is_non_json_name = cand_non_json
            if is_owner_or_scope:
                try:
                    # Object stores keep an object as a folder named after its key; evidence is always a file.
                    is_owner_or_scope = not entry.is_dir(follow_symlinks=False)
                except OSError:
                    pass
            is_foreign_auth_evidence = False
            if is_non_json_name and _is_secrets_dir_name(os.path.dirname(cur)):
                if authority_phys_str is None or _compare_path_key(cur) != _compare_path_key(authority_phys_str):
                    try:
                        is_reg = entry.is_file(follow_symlinks=False)
                    except OSError:
                        is_reg = False
                    if is_reg:
                        is_foreign_auth_evidence = True
            if is_owner_or_scope or is_foreign_auth_evidence:
                detail = ""
                if is_owner_or_scope:
                    doc = _open_regular_json_no_follow(entry.path, "MARKER_INSIDE_BIND", expected_role, strict=False)
                    if doc:
                        detail = (
                            f" (project={doc.get('project')!r}, role={doc.get('role')!r}, "
                            f"authority={doc.get('authority_root')!r}, target={doc.get('realpath')!r})"
                        )
                else:
                    detail = f" (project={os.path.basename(cur)!r}, authority={cur!r})"
                raise ConfigError(
                    "MARKER_INSIDE_BIND",
                    f"Bind directory {target_dir} contains existing scope/ownership evidence {entry.path}{detail}.",
                    key=expected_role,
                )
            try:
                is_sub = entry.is_dir(follow_symlinks=False)
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                    continue
                if not fail_on_incomplete and exc.errno in (errno.EACCES, errno.EPERM):
                    continue
                raise ConfigError(
                    "BIND_INSPECTION_INCOMPLETE",
                    f"Cannot inspect entry {entry.path} inside proposed bind {target_dir} ({exc.strerror or exc}).{conflict_hint}",
                    key=expected_role,
                ) from exc
            if is_sub:
                if moved_bind_inos:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                            continue
                        if not fail_on_incomplete and exc.errno in (errno.EACCES, errno.EPERM):
                            continue
                        raise ConfigError(
                            "BIND_INSPECTION_INCOMPLETE",
                            f"Cannot stat entry {entry.path} inside proposed bind {target_dir} ({exc.strerror or exc}).{conflict_hint}",
                            key=expected_role,
                        ) from exc
                    cand_list = moved_bind_inos.get(int(st.st_ino))
                    if cand_list:
                        cand_fs_id = _fs_id(entry.path)
                        cand_birth = _birth_ns(entry.path)
                        for m_proj, m_role, m_real, m_scope, m_dev, m_fs_id, m_birth in cand_list:
                            if _same_object_fs(m_dev, m_fs_id, m_birth, int(st.st_dev), cand_fs_id, cand_birth):
                                raise ConfigError(
                                    "MARKER_INSIDE_BIND",
                                    f"Bind directory {target_dir} encloses moved {m_role!r} bind {entry.path} "
                                    f"(recorded at {m_real}, owned by project={m_proj!r}, scope={m_scope}). "
                                    "Use that owning project or remove stale ownership evidence if the directory was intentionally deleted or reassigned.",
                                    key=expected_role,
                                )
                stack.append(entry.path)


def _dir_has_authority_evidence(cand_dir, role, neighbour=False):
    for ev in _AUTHORITY_EVIDENCE:
        if neighbour and ev == "install.lock":
            continue
        ev_path = os.path.join(cand_dir, ev)
        try:
            st = os.lstat(ev_path)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                continue
            if neighbour and exc.errno in (errno.EACCES, errno.EPERM):
                return None
            raise ConfigError(
                "BIND_OWNERSHIP_CONFLICT",
                f"Cannot inspect potential project authority evidence {ev_path} ({exc.strerror or exc}).",
                key=role,
            ) from exc
        if not stat.S_ISREG(st.st_mode):
            continue
        return ev_path
    return None


def _check_not_inside_foreign_authority(
    path_real,
    role,
    authority_phys_str,
    own_secrets_phys=None,
    marker_path=None,
):
    """Reject placing a bind, marker, or authority inside any foreign deploy-dir's secrets/<project> tree."""
    own_auth_key = _compare_path_key(authority_phys_str)
    own_sec_key = _compare_path_key(own_secrets_phys) if own_secrets_phys else None
    seen_cur = set()
    checked_secret_roots = set()
    starts = [path_real]
    if marker_path:
        starts.append(os.path.dirname(marker_path))
    for start in starts:
        cur = start
        while cur and cur != "/":
            cur_key = _compare_path_key(cur)
            if cur_key in seen_cur:
                break
            seen_cur.add(cur_key)
            parent_dir = os.path.dirname(cur)
            if parent_dir and parent_dir != cur and _is_secrets_dir_name(parent_dir):
                parent_key = _compare_path_key(parent_dir)
                if own_sec_key is None or parent_key != own_sec_key:
                    if cur_key != own_auth_key:
                        ev_path = _dir_has_authority_evidence(cur, role)
                        if ev_path is not None:
                            raise ConfigError(
                                "MARKER_INSIDE_BIND",
                                f"Path {path_real} for {role} overlaps the private authority directory "
                                f"of another project ({cur}, evidence={ev_path}).",
                                key=role,
                            )
                    if parent_key not in checked_secret_roots and role != "deployment.deploy_dir":
                        checked_secret_roots.add(parent_key)
                        try:
                            with os.scandir(parent_dir) as it:
                                sec_entries = list(it)
                        except OSError as exc:
                            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.EACCES, errno.EPERM):
                                sec_entries = []
                            else:
                                raise ConfigError(
                                    "BIND_OWNERSHIP_CONFLICT",
                                    f"Cannot inspect potential foreign secrets directory {parent_dir} ({exc.strerror or exc}).",
                                    key=role,
                                ) from exc
                        for entry in sec_entries:
                            try:
                                is_sub = entry.is_dir(follow_symlinks=False)
                            except OSError as exc:
                                if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.EACCES, errno.EPERM):
                                    continue
                                raise ConfigError(
                                    "BIND_OWNERSHIP_CONFLICT",
                                    f"Cannot inspect entry {entry.path} inside potential foreign secrets directory {parent_dir} ({exc.strerror or exc}).",
                                    key=role,
                                ) from exc
                            if not is_sub:
                                continue
                            entry_phys = _canonical_physical_path(entry.path)
                            if _compare_path_key(entry_phys) == own_auth_key:
                                continue
                            ev_path = _dir_has_authority_evidence(entry.path, role, neighbour=True)
                            if ev_path is not None:
                                raise ConfigError(
                                    "MARKER_INSIDE_BIND",
                                    f"Path {path_real} for {role} falls inside foreign secrets root "
                                    f"{parent_dir} (containing project authority {entry_phys}, evidence={ev_path}).",
                                    key=role,
                                )
            nxt = parent_dir
            if not nxt or nxt == cur:
                break
            cur = nxt


def _check_authority_not_inside_bind(
    authority_phys,
    clean_project,
    validated_own_binds=None,
    scope_file=None,
    is_secrets_root=None,
):
    """Reject placing DEPLOY_DIR / secrets / authority_root inside any existing bind directory."""
    auth_str = str(authority_phys)
    own_secrets = (
        str(authority_phys.parent)
        if (is_secrets_root if is_secrets_root is not None else _is_secrets_dir_name(str(authority_phys.parent)))
        else None
    )
    cand = auth_str
    while cand and cand != "/":
        _check_dir_markers(cand, "deployment.deploy_dir", clean_project, auth_str, allow_same_owner=False)
        nxt = os.path.dirname(cand)
        if nxt == cand:
            break
        cand = nxt
    _check_not_inside_foreign_authority(
        auth_str,
        "deployment.deploy_dir",
        auth_str,
        own_secrets_phys=own_secrets,
    )
    if validated_own_binds and scope_file is not None:
        auth_ident = _stat_dir_identity(auth_str)
        ancestors = _collect_strict_ancestors(auth_str)
        _check_recorded_binds(
            validated_own_binds,
            clean_project,
            str(scope_file),
            "deployment.deploy_dir",
            auth_str,
            auth_ident,
            ancestors,
            cross_role_only=True,
        )
    _check_other_project_scopes(
        authority_phys,
        clean_project,
        auth_str,
        "deployment.deploy_dir",
        secrets_dir=Path(own_secrets) if own_secrets else None,
    )


def _check_other_project_scopes(authority_phys, clean_project, bind_real, bind_role, marker_path=None, secrets_dir=None):
    """Detect cross-project nested or overlapping binds recorded in sibling secrets/*/.mega2-scope.json files."""
    if secrets_dir is None:
        secrets_dir = authority_phys.parent
        if not _is_secrets_dir_name(str(secrets_dir)):
            return {}
    else:
        secrets_dir = Path(secrets_dir)
    try:
        sec_st = os.lstat(secrets_dir)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return {}
        raise ConfigError(
            "BIND_OWNERSHIP_CONFLICT",
            f"Cannot inspect secrets root {secrets_dir} ({exc.strerror or exc}).",
            key=bind_role,
        ) from exc
    if stat.S_ISLNK(sec_st.st_mode):
        raise ConfigError("UNSAFE_PATH", f"Refusing to access secrets directory through a symlink: {secrets_dir}", key=bind_role)
    if not stat.S_ISDIR(sec_st.st_mode):
        return {}
    try:
        children = list(os.scandir(secrets_dir))
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return {}
        raise ConfigError(
            "BIND_OWNERSHIP_CONFLICT",
            f"Cannot list sibling scopes in {secrets_dir} ({exc.strerror or exc}).",
            key=bind_role,
        ) from exc
    bind_ident = _stat_dir_identity(bind_real)
    ancestors = _collect_strict_ancestors(bind_real)
    moved_sibling_inos = {}
    for entry in children:
        if entry.name == authority_phys.name:
            continue
        try:
            is_sub = entry.is_dir(follow_symlinks=False)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                continue
            raise ConfigError(
                "BIND_OWNERSHIP_CONFLICT",
                f"Cannot inspect sibling scope directory {entry.path} ({exc.strerror or exc}).",
                key=bind_role,
            ) from exc
        if not is_sub:
            continue
        sibling_auth_phys = _canonical_physical_path(entry.path)
        if _compare_path_key(sibling_auth_phys) == _compare_path_key(str(authority_phys)):
            continue
        if _paths_overlap(bind_real, sibling_auth_phys) or (marker_path and _paths_overlap(marker_path, sibling_auth_phys)):
            raise ConfigError(
                "MARKER_INSIDE_BIND",
                f"Bind directory {bind_real} for {bind_role} overlaps sibling project authority "
                f"{sibling_auth_phys} (project={entry.name!r}).",
                key=bind_role,
            )
        scope_file = os.path.join(entry.path, ".mega2-scope.json")
        try:
            os.lstat(scope_file)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                continue
            raise ConfigError(
                "BIND_OWNERSHIP_CONFLICT",
                f"Cannot inspect sibling scope evidence {scope_file} ({exc.strerror or exc}).",
                key=bind_role,
            ) from exc
        doc = _open_regular_json_no_follow(scope_file, "BIND_OWNERSHIP_CONFLICT", bind_role, strict=True)
        if doc is None:
            continue
        other_proj, other_auth_phys, validated_binds = _validate_scope_doc(doc, scope_file, bind_role)
        if other_proj == clean_project and _compare_path_key(other_auth_phys) == _compare_path_key(str(authority_phys)):
            continue
        if _paths_overlap(bind_real, other_auth_phys) or (marker_path and _paths_overlap(marker_path, other_auth_phys)):
            raise ConfigError(
                "MARKER_INSIDE_BIND",
                f"Bind directory {bind_real} for {bind_role} overlaps sibling project authority "
                f"{other_auth_phys} (project={other_proj!r}, scope={scope_file}).",
                key=bind_role,
            )
        _merge_moved_inos(
            moved_sibling_inos,
            _check_recorded_binds(
                validated_binds,
                other_proj,
                scope_file,
                bind_role,
                bind_real,
                bind_ident,
                ancestors,
                marker_path=marker_path,
                cross_role_only=False,
            ),
        )
    return moved_sibling_inos


def _encode_private_json(payload):
    return (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _write_private_json(path, payload, private_parent, encoded_data=None, key="deployment.deploy_dir"):
    target = Path(path)
    if os.path.islink(str(target)):
        raise ConfigError("UNSAFE_PATH", "Refusing to write JSON through a symlink.", key=key)
    try:
        if private_parent:
            parent_str = str(target.parent)
            if os.path.islink(parent_str):
                raise ConfigError("UNSAFE_PATH", "Refusing to write JSON into a symlinked parent directory.", key=key)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(target.parent, 0o700)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigError(
            "BIND_PATH_UNCREATABLE",
            f"Cannot prepare parent directory for {target}: {exc.strerror or exc}.",
            key=key,
        ) from exc
    data = encoded_data if encoded_data is not None else _encode_private_json(payload)
    return _atomic_write_bytes(target, data, mode=0o600, key=key)


def validate_scope(
    authority_root,
    project,
    binds,
    dry_run=False,
    max_descendant_dirs=MAX_DESCENDANT_DIRS,
    pending_compose_file=None,
    platform=None,
):
    """Pure read-only preflight: physical identity, creatable binds, overlap, and foreign ownership."""
    clean_project = resolve_project_name(cli_project=project)
    if platform is not None:
        if platform not in ("macos", "linux"):
            raise ConfigError("INVALID_VALUE", "expected macos or linux", key="deployment.platform")
        if platform == "macos":
            schema.validate_macos_orb_project(clean_project)
    authority, authority_phys, scope_target, is_secrets_root = _validate_authority_root(authority_root)
    authority_phys_str = str(authority_phys)
    secrets_phys = (
        str(authority_phys.parent)
        if (is_secrets_root or _is_secrets_dir_name(str(authority_phys.parent)))
        else None
    )
    validated_own_binds = []
    active_own_count = 0
    has_own_scope = False

    try:
        os.lstat(scope_target)
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTDIR):
            raise ConfigError(
                "BIND_OWNERSHIP_CONFLICT",
                f"Cannot inspect existing scope evidence {scope_target} ({exc.strerror or exc}).",
                key="deployment.deploy_dir",
            ) from exc
    else:
        doc = _open_regular_json_no_follow(str(scope_target), "BIND_OWNERSHIP_CONFLICT", "deployment.deploy_dir", strict=True)
        if doc is not None:
            has_own_scope = True
            raw_doc_proj, doc_auth, validated_own_binds = _validate_scope_doc(
                doc, str(scope_target), "deployment.deploy_dir"
            )
            active_own_count = len(doc["binds"])
            if raw_doc_proj != clean_project or _compare_path_key(doc_auth) != _compare_path_key(authority_phys_str):
                raise ConfigError(
                    "BIND_OWNERSHIP_CONFLICT",
                    f"Existing scope evidence at {scope_target} belongs to project={raw_doc_proj!r}, authority={doc.get('authority_root')!r}.",
                    key="deployment.project_name",
                )

    _check_authority_not_inside_bind(
        authority_phys,
        clean_project,
        validated_own_binds=validated_own_binds,
        scope_file=scope_target,
        is_secrets_root=is_secrets_root,
    )

    pending_compose_phys = None
    if pending_compose_file is not None:
        pending_compose_phys = _validate_pending_compose_file(pending_compose_file)
        if _paths_overlap(pending_compose_phys, authority_phys_str):
            raise ConfigError(
                "INVALID_VALUE",
                f"Planned Compose file destination {pending_compose_phys} overlaps authority path {authority_phys_str}.",
                key="deployment.deploy_dir",
            )

    if dry_run or os.environ.get("DL45_DRY_RUN") == "1" or not binds:
        return {
            "valid": True,
            "binds": [],
            "owned_roles": set(),
            "has_own_scope": has_own_scope,
            "validated_own_binds": validated_own_binds,
            "authority": authority,
            "authority_phys": authority_phys,
            "scope_target": scope_target,
            "clean_project": clean_project,
            "is_secrets_root": is_secrets_root,
        }

    seen_roles = set()
    entries = []
    for item in binds:
        role = item.get("role")
        host_path = item.get("host_path")
        if role not in schema.BIND_ROLES:
            raise ConfigError("INVALID_VALUE", "Unknown bind role.", key=role)
        if role in seen_roles:
            raise ConfigError("INVALID_VALUE", "Duplicate bind role.", key=role)
        seen_roles.add(role)
        real = _resolve_bind_path(host_path, role)
        if not os.path.exists(real):
            anc = _nearest_existing_ancestor(real)
            if not os.path.isdir(str(anc)):
                raise ConfigError(
                    "INVALID_VALUE",
                    f"Cannot create bind directory {real}: ancestor {anc} is not a directory.",
                    key=role,
                )
            if not os.access(anc, os.W_OK | os.X_OK):
                raise ConfigError(
                    "BIND_PATH_UNCREATABLE",
                    f"Cannot create missing bind directory {real}: ancestor {anc} is not writable.",
                    key=role,
                )
        marker = owner_marker_path(real, role)
        if os.path.islink(marker):
            raise ConfigError("UNSAFE_PATH", f"Refusing to write bind ownership marker through a symlink: {marker}", key=role)
        if os.path.isdir(marker):
            raise ConfigError("INVALID_VALUE", f"Marker path cannot be a directory: {marker}", key=role)
        marker_ancestor = _nearest_existing_ancestor(os.path.dirname(marker))
        writable = os.path.exists(str(marker_ancestor)) and os.path.isdir(str(marker_ancestor)) and os.access(marker_ancestor, os.W_OK | os.X_OK)
        if writable:
            _validate_fs_path_limits(
                real,
                role,
                "Bind path",
                check_parent_files=(os.path.basename(marker), _ATOMIC_TMP_SAMPLE),
            )
        entries.append((role, real, marker, writable))

    scope_phys = os.path.join(authority_phys_str, ".mega2-scope.json")
    for idx, (r1, real1, marker1, _w1) in enumerate(entries):
        if _paths_overlap(authority_phys_str, real1) or _paths_overlap(scope_phys, real1):
            raise ConfigError(
                "MARKER_INSIDE_BIND",
                f"Authority scope path {authority_phys_str} overlaps {r1} bind directory {real1}.",
                key=r1,
            )
        if secrets_phys and (_paths_overlap(secrets_phys, real1) or _paths_overlap(secrets_phys, marker1)):
            raise ConfigError(
                "MARKER_INSIDE_BIND",
                f"Bind or marker path for {r1} ({real1}) overlaps secrets root {secrets_phys}.",
                key=r1,
            )
        _check_not_inside_foreign_authority(
            real1,
            r1,
            authority_phys_str,
            own_secrets_phys=secrets_phys,
            marker_path=marker1,
        )
        if pending_compose_phys and (_paths_overlap(pending_compose_phys, real1) or _paths_overlap(pending_compose_phys, marker1)):
            raise ConfigError(
                "MARKER_INSIDE_BIND",
                f"Bind or marker path for {r1} ({real1}) overlaps planned Compose file destination {pending_compose_phys}.",
                key=r1,
            )
        for jdx, (r2, real2, _marker2, _w2) in enumerate(entries):
            if idx == jdx:
                continue
            if _paths_overlap(real1, real2):
                raise ConfigError(
                    "BIND_PATH_OVERLAP",
                    f"Bind directories for {r1} ({real1}) and {r2} ({real2}) overlap.",
                    key=r2,
                )
            if _paths_overlap(marker1, real2):
                raise ConfigError(
                    "MARKER_INSIDE_BIND",
                    f"Owner marker for {r1} ({marker1}) would fall inside {r2} bind directory ({real2}).",
                    key=r1,
                )

    # Check exact ownership, ancestor bind markers, descendant markers (reverse nesting), and recorded scopes.
    owned_roles = set()
    override_file = authority_phys / "deploy-local.compose.yml"
    requested_role_paths = {r: _compare_path_key(real_path) for r, real_path, _m, _w in entries}
    for role, real, marker, _w in entries:
        marker_owned, marker_conflict, marker_conflict_paths = _check_dir_markers(
            real, role, clean_project, authority_phys_str, allow_same_owner=True
        )
        anc = os.path.dirname(real)
        while anc and anc != "/":
            _check_dir_markers(anc, role, clean_project, authority_phys_str, allow_same_owner=False)
            next_anc = os.path.dirname(anc)
            if next_anc == anc:
                break
            anc = next_anc
        scope_owned, scope_conflict = _own_scope_bind_status(validated_own_binds, role, real)
        real_ident = _stat_dir_identity(real)
        real_ancestors = _collect_strict_ancestors(real)
        moved_own_inos = _check_recorded_binds(
            validated_own_binds,
            clean_project,
            str(scope_target),
            role,
            real,
            real_ident,
            real_ancestors,
            marker_path=marker,
            cross_role_only=True,
            requested_role_paths=requested_role_paths,
        )
        moved_sibling_inos = _check_other_project_scopes(
            authority_phys,
            clean_project,
            real,
            role,
            marker_path=marker,
            secrets_dir=Path(secrets_phys) if secrets_phys else None,
        )
        has_identity_conflict = (marker_conflict and not scope_owned) or scope_conflict
        already_owned = (not has_identity_conflict) and (
            marker_owned
            or scope_owned
            or (not has_own_scope and _override_has_bind(override_file, role, real))
        )
        if already_owned:
            owned_roles.add(role)
        moved_bind_inos = {}
        _merge_moved_inos(moved_bind_inos, moved_own_inos)
        _merge_moved_inos(moved_bind_inos, moved_sibling_inos)
        identity_conflict_paths = list(marker_conflict_paths) + ([str(scope_target)] if scope_conflict else [])
        _check_descendant_markers(
            real,
            role,
            max_dirs=max_descendant_dirs,
            fail_on_incomplete=not already_owned,
            moved_bind_inos=moved_bind_inos,
            identity_conflict_paths=identity_conflict_paths,
            authority_phys_str=authority_phys_str,
        )

    if entries:
        retained_combined = []
        if validated_own_binds:
            preflight_active_keys = {_compare_path_key(real_path) for _r, real_path, _m, _w in entries}
            preflight_active_idents = [
                ident for ident in (_stat_dir_identity(real_path) for _r, real_path, _m, _w in entries) if ident is not None
            ]
            retained_combined = _compute_retained_binds(
                validated_own_binds,
                active_own_count,
                preflight_active_keys,
                preflight_active_idents,
                scope_target,
                clean_project,
            )
        projected_recorded = []
        max_i64 = (1 << 63) - 1
        max_fs = "uuid:" + ("0" * 64)
        for p_role, p_real, _p_m, _p_w in entries:
            p_ident = _stat_dir_identity(p_real)
            if p_ident is not None:
                p_dev, p_ino, p_fs_id, p_birth = p_ident
                p_row = {
                    "role": p_role,
                    "realpath": p_real,
                    "dev": p_dev,
                    "ino": p_ino,
                    "st_dev": p_dev,
                    "st_ino": p_ino,
                }
                if p_fs_id is not None:
                    p_row["fs_id"] = p_fs_id
                if p_birth is not None:
                    p_row["birth"] = p_birth
            else:
                p_row = {
                    "role": p_role,
                    "realpath": p_real,
                    "dev": max_i64,
                    "ino": max_i64,
                    "st_dev": max_i64,
                    "st_ino": max_i64,
                    "fs_id": max_fs,
                    "birth": max_i64,
                }
            projected_recorded.append(p_row)
        projected_recorded.sort(key=lambda row: row["role"])
        projected_payload = {
            "authority_schema": schema.AUTHORITY_SCHEMA,
            "authority_root": authority_phys_str,
            "binds": projected_recorded,
            "project": clean_project,
        }
        if retained_combined:
            projected_payload["retained_binds"] = retained_combined
        projected_bytes = _encode_private_json(projected_payload)
        if len(projected_bytes) > MAX_EVIDENCE_BYTES:
            raise ConfigError(
                "BIND_OWNERSHIP_CONFLICT",
                f"Project {clean_project!r} scope evidence {scope_target} would exceed size limit "
                f"({len(projected_bytes)} > {MAX_EVIDENCE_BYTES} bytes). Reconcile or remove stale entries in {scope_target}.",
                key="deployment.deploy_dir",
            )

    return {
        "valid": True,
        "binds": entries,
        "owned_roles": owned_roles,
        "has_own_scope": has_own_scope,
        "validated_own_binds": validated_own_binds,
        "active_own_count": active_own_count,
        "authority": authority,
        "authority_phys": authority_phys,
        "scope_target": scope_target,
        "clean_project": clean_project,
        "pending_compose_phys": pending_compose_phys,
        "is_secrets_root": is_secrets_root,
    }


def _compute_retained_binds(
    validated_own_binds,
    active_own_count,
    active_keys,
    active_idents,
    scope_target,
    clean_project,
):
    retained_active = {}
    retained_history = {}
    ordered_own = list(validated_own_binds[active_own_count:]) + list(validated_own_binds[:active_own_count])
    for rec, rec_real in ordered_own:
        rec_key = _compare_path_key(rec_real)
        if any(
            a_ino == rec["ino"] and _same_object_fs(rec["dev"], rec.get("fs_id"), rec.get("birth"), a_dev, a_fs, a_birth)
            for a_dev, a_ino, a_fs, a_birth in active_idents
        ):
            continue
        replaced = rec_key in active_keys
        kept = dict(rec)
        if replaced or rec.get("identity_only") or os.path.isfile(owner_marker_path(rec_real, rec["role"])):
            kept["identity_only"] = True
        else:
            try:
                st_prev = os.lstat(rec_real)
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                    kept["identity_only"] = True
                else:
                    kept.pop("identity_only", None)
            else:
                if stat.S_ISDIR(st_prev.st_mode) and _same_place(
                    rec["ino"],
                    rec.get("birth"),
                    int(st_prev.st_ino),
                    _birth_ns(rec_real),
                    rec_fs_id=rec.get("fs_id"),
                    cand_fs_id=_fs_id(rec_real),
                ):
                    kept.pop("identity_only", None)
                else:
                    kept["identity_only"] = True
        if kept.get("identity_only"):
            hkey = (kept["role"], rec_key, kept.get("fs_id") or kept["dev"], kept["ino"], kept.get("birth"))
            retained_history.pop(hkey, None)
            retained_history[hkey] = kept
        else:
            retained_active[(kept["role"], rec_key)] = kept
    retained_active_list = sorted(retained_active.values(), key=lambda row: (row["role"], row["realpath"]))
    retained_history_list = list(retained_history.values())
    retained_combined = retained_active_list + retained_history_list
    if len(retained_combined) > MAX_RETAINED_IDENTITY_BINDS:
        raise ConfigError(
            "BIND_OWNERSHIP_CONFLICT",
            f"Project {clean_project!r} scope evidence {scope_target} already tracks "
            f"{len(retained_combined)} retained bind records (limit {MAX_RETAINED_IDENTITY_BINDS}); "
            "refusing automatic eviction because moved data directories may still exist. "
            f"Reconcile or remove stale entries in {scope_target} before rotating additional bind paths.",
            key="deployment.deploy_dir",
        )
    return retained_combined


def write_scope(
    authority_root,
    project,
    binds,
    dry_run=False,
    max_descendant_dirs=MAX_DESCENDANT_DIRS,
    pending_compose_file=None,
    platform=None,
):
    """Validate everything, realize directories, re-verify realized physical set, then publish scope & markers."""
    plan = validate_scope(
        authority_root,
        project,
        binds,
        dry_run=dry_run,
        max_descendant_dirs=max_descendant_dirs,
        pending_compose_file=pending_compose_file,
        platform=platform,
    )
    entries = plan["binds"]
    if not entries:
        return {"written": False, "scope_path": None, "markers": [], "unwritable_marker_parents": []}

    authority = plan["authority"]
    scope_target = plan["scope_target"]
    clean_project = plan["clean_project"]
    owned_roles = set(plan.get("owned_roles") or ())
    has_own_scope = bool(plan.get("has_own_scope"))
    validated_own_binds = plan.get("validated_own_binds") or []
    active_own_count = int(plan.get("active_own_count") or 0)
    is_secrets_root = bool(plan.get("is_secrets_root"))

    # Phase A: create directories without writing any ownership markers yet.
    try:
        authority.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(authority, 0o700)
        if is_secrets_root or _is_secrets_dir_name(str(authority.parent)):
            os.chmod(authority.parent, 0o700)
    except OSError as exc:
        raise ConfigError(
            "BIND_PATH_UNCREATABLE",
            f"Cannot prepare authority directory {authority}: {exc.strerror or exc}.",
            key="deployment.deploy_dir",
        ) from exc
    authority_phys_now = _canonical_physical_path(str(authority))

    realized = []
    created_in_phase_a = set()
    for role, real, _marker, writable in entries:
        if not os.path.exists(real):
            created_in_phase_a.add(role)
        try:
            os.makedirs(real, mode=0o700, exist_ok=True)
            real_now = _canonical_physical_path(real)
            info = os.stat(real_now)
        except OSError as exc:
            raise ConfigError(
                "BIND_PATH_UNCREATABLE",
                f"Cannot create or inspect bind directory {real}: {exc.strerror or exc}.",
                key=role,
            ) from exc
        marker_now = owner_marker_path(real_now, role)
        if os.path.islink(marker_now):
            raise ConfigError("UNSAFE_PATH", f"Refusing to write bind ownership marker through a symlink: {marker_now}", key=role)
        realized.append((role, real_now, info, marker_now, writable))

    # Phase B: re-verify realized physical set for inode collisions, overlap, ancestors, descendants, and scopes.
    _check_authority_not_inside_bind(
        Path(authority_phys_now),
        clean_project,
        validated_own_binds=validated_own_binds,
        scope_file=scope_target,
        is_secrets_root=is_secrets_root,
    )
    scope_phys_now = os.path.join(authority_phys_now, ".mega2-scope.json")
    secrets_phys_now = (
        str(Path(authority_phys_now).parent)
        if (is_secrets_root or _is_secrets_dir_name(str(Path(authority_phys_now).parent)))
        else None
    )
    pending_compose_now = _validate_pending_compose_file(pending_compose_file) if pending_compose_file is not None else plan.get("pending_compose_phys")
    seen_ids = {}
    override_now = Path(authority_phys_now) / "deploy-local.compose.yml"
    realized_role_paths = {r: _compare_path_key(real_path) for r, real_path, _i, _m, _w in realized}
    realized_idents = {}
    for idx, (r1, real1, info1, marker1, _w1) in enumerate(realized):
        file_id = (int(info1.st_dev), int(info1.st_ino))
        if file_id in seen_ids:
            other_role = seen_ids[file_id]
            raise ConfigError(
                "BIND_PATH_OVERLAP",
                f"Bind directories for {other_role} and {r1} resolve to the same physical directory {real1}.",
                key=r1,
            )
        seen_ids[file_id] = r1
        if _paths_overlap(authority_phys_now, real1) or _paths_overlap(scope_phys_now, real1):
            raise ConfigError(
                "MARKER_INSIDE_BIND",
                f"Authority scope path {authority_phys_now} overlaps {r1} bind directory {real1}.",
                key=r1,
            )
        if secrets_phys_now and (_paths_overlap(secrets_phys_now, real1) or _paths_overlap(secrets_phys_now, marker1)):
            raise ConfigError(
                "MARKER_INSIDE_BIND",
                f"Bind or marker path for {r1} ({real1}) overlaps secrets root {secrets_phys_now}.",
                key=r1,
            )
        _check_not_inside_foreign_authority(
            real1,
            r1,
            authority_phys_now,
            own_secrets_phys=secrets_phys_now,
            marker_path=marker1,
        )
        if pending_compose_now and (_paths_overlap(pending_compose_now, real1) or _paths_overlap(pending_compose_now, marker1)):
            raise ConfigError(
                "MARKER_INSIDE_BIND",
                f"Bind or marker path for {r1} ({real1}) overlaps planned Compose file destination {pending_compose_now}.",
                key=r1,
            )
        for jdx, (r2, real2, _info2, _marker2, _w2) in enumerate(realized):
            if idx == jdx:
                continue
            if _paths_overlap(real1, real2):
                raise ConfigError(
                    "BIND_PATH_OVERLAP",
                    f"Bind directories for {r1} ({real1}) and {r2} ({real2}) overlap.",
                    key=r2,
                )
            if _paths_overlap(marker1, real2):
                raise ConfigError(
                    "MARKER_INSIDE_BIND",
                    f"Owner marker for {r1} ({marker1}) would fall inside {r2} bind directory ({real2}).",
                    key=r1,
                )
        marker_owned, marker_conflict, marker_conflict_paths = _check_dir_markers(
            real1, r1, clean_project, authority_phys_now, allow_same_owner=True
        )
        anc = os.path.dirname(real1)
        while anc and anc != "/":
            _check_dir_markers(anc, r1, clean_project, authority_phys_now, allow_same_owner=False)
            next_anc = os.path.dirname(anc)
            if next_anc == anc:
                break
            anc = next_anc
        scope_owned, scope_conflict = _own_scope_bind_status(validated_own_binds, r1, real1)
        real1_ident = (int(info1.st_dev), int(info1.st_ino), _fs_id(real1), _birth_ns(real1))
        realized_idents[r1] = real1_ident
        real1_ancestors = _collect_strict_ancestors(real1)
        moved_own_inos = _check_recorded_binds(
            validated_own_binds,
            clean_project,
            str(scope_target),
            r1,
            real1,
            real1_ident,
            real1_ancestors,
            marker_path=marker1,
            cross_role_only=True,
            requested_role_paths=realized_role_paths,
            newly_created_roles=created_in_phase_a,
        )
        moved_sibling_inos = _check_other_project_scopes(
            Path(authority_phys_now),
            clean_project,
            real1,
            r1,
            marker_path=marker1,
            secrets_dir=Path(secrets_phys_now) if secrets_phys_now else None,
        )
        has_conflict = (marker_conflict and not scope_owned) or scope_conflict
        phase_b_owned = (not has_conflict) and (
            marker_owned
            or scope_owned
            or r1 in owned_roles
            or (not has_own_scope and _override_has_bind(override_now, r1, real1))
        )
        moved_bind_inos = {}
        _merge_moved_inos(moved_bind_inos, moved_own_inos)
        _merge_moved_inos(moved_bind_inos, moved_sibling_inos)
        identity_conflict_paths = list(marker_conflict_paths) + ([str(scope_target)] if scope_conflict else [])
        _check_descendant_markers(
            real1,
            r1,
            max_dirs=max_descendant_dirs,
            fail_on_incomplete=not phase_b_owned,
            moved_bind_inos=moved_bind_inos,
            identity_conflict_paths=identity_conflict_paths,
            authority_phys_str=authority_phys_now,
        )

    # Phase C: prepare & size-check scope manifest and markers before writing anything.
    recorded = []
    pending_markers = []
    unwritable_parents = []
    for role, real_now, info, marker_now, writable in realized:
        _rdev, _rino, rfs_id, rbirth = realized_idents[role]
        row = {
            "role": role,
            "realpath": real_now,
            "dev": int(info.st_dev),
            "ino": int(info.st_ino),
            "st_dev": int(info.st_dev),
            "st_ino": int(info.st_ino),
        }
        if rfs_id is not None:
            row["fs_id"] = rfs_id
        if rbirth is not None:
            row["birth"] = rbirth
        recorded.append(row)
        parent_now = os.path.dirname(marker_now)
        if writable and os.access(parent_now, os.W_OK | os.X_OK):
            marker_payload = {
                "authority_schema": schema.AUTHORITY_SCHEMA,
                "authority_root": authority_phys_now,
                "dev": int(info.st_dev),
                "ino": int(info.st_ino),
                "project": clean_project,
                "realpath": real_now,
                "role": role,
            }
            if rfs_id is not None:
                marker_payload["fs_id"] = rfs_id
            if rbirth is not None:
                marker_payload["birth"] = rbirth
            pending_markers.append((marker_now, marker_payload, role))
        else:
            unwritable_parents.append({"role": role, "parent": parent_now})

    active_keys = {_compare_path_key(row["realpath"]) for row in recorded}
    active_idents = [(row["dev"], row["ino"], row.get("fs_id"), row.get("birth")) for row in recorded]
    retained_combined = _compute_retained_binds(
        validated_own_binds,
        active_own_count,
        active_keys,
        active_idents,
        scope_target,
        clean_project,
    )

    recorded.sort(key=lambda row: row["role"])
    scope_payload = {
        "authority_schema": schema.AUTHORITY_SCHEMA,
        "authority_root": authority_phys_now,
        "binds": recorded,
        "project": clean_project,
    }
    if retained_combined:
        scope_payload["retained_binds"] = retained_combined
    encoded_scope = _encode_private_json(scope_payload)
    if len(encoded_scope) > MAX_EVIDENCE_BYTES:
        raise ConfigError(
            "BIND_OWNERSHIP_CONFLICT",
            f"Project {clean_project!r} scope evidence {scope_target} would exceed size limit "
            f"({len(encoded_scope)} > {MAX_EVIDENCE_BYTES} bytes). Reconcile or remove stale entries in {scope_target}.",
            key="deployment.deploy_dir",
        )

    for unwritable in unwritable_parents:
        sys.stderr.write(
            f"WARNING: bind_parent is not writable for {unwritable['role']} marker ({unwritable['parent']}); recorded in .mega2-scope.json only (cross-MEGA2_DEPLOY_DIR ownership detection is unavailable without a sibling marker).\n"
        )
    markers = []
    for marker_now, marker_payload, m_role in pending_markers:
        _write_private_json(marker_now, marker_payload, private_parent=False, key=m_role)
        markers.append(marker_now)
    scope_path = _write_private_json(scope_target, scope_payload, private_parent=True, encoded_data=encoded_scope)
    return {
        "written": True,
        "scope_path": str(scope_path),
        "markers": markers,
        "unwritable_marker_parents": unwritable_parents,
    }


def _yaml_service_keys(path):
    """Extract only top-level Compose `services:` mapping keys, ignoring labels/paths/comments."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return set()
    keys = set()
    in_services = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            in_services = line.rstrip() == "services:" or line.startswith("services:")
            continue
        if not in_services:
            continue
        if len(line) > 2 and line[:2] == "  " and not line[2].isspace():
            head = line[2:].split("#", 1)[0].strip()
            if head.endswith(":"):
                name = head[:-1].strip().strip('"').strip("'")
                if name:
                    keys.add(name)
    return keys


def detect_stack_mode(secrets_proj_dir):
    """Classify project stack mode using complete/authoritative service keys (megaui/storage/unknown)."""
    base = Path(secrets_proj_dir)
    megaui_svcs = {"megaui-next", "website-next", "megaui-collab", "website-db-init"}
    labels_file = base / "scope-labels.yml"
    if os.path.isfile(str(labels_file)):
        keys = _yaml_service_keys(labels_file)
        if keys & megaui_svcs:
            return "megaui"
        if "mega2" in keys:
            return "storage"
    # Partial overrides / gateway configs may omit megaui services when only shared mega2 settings change;
    # they can identify megaui positively, never storage-only on their own.
    override_file = base / "deploy-local.compose.yml"
    if os.path.isfile(str(override_file)):
        keys = _yaml_service_keys(override_file)
        if keys & megaui_svcs:
            return "megaui"
    gateway_file = base / "gateway.json"
    if os.path.isfile(str(gateway_file)):
        doc = _open_regular_json_no_follow(str(gateway_file), "INVALID_VALUE", "deployment.deploy_dir", strict=False)
        if isinstance(doc, dict) and isinstance(doc.get("services"), dict):
            g_keys = set(doc["services"].keys())
            if g_keys & megaui_svcs:
                return "megaui"
    return "unknown"


def recorded_rustfs_container_status(secrets_proj_dir):
    """Return ('set', name), ('absent', ''), or ('unrecorded', '') from scope-labels.yml."""
    labels_file = Path(secrets_proj_dir) / "scope-labels.yml"
    try:
        text = labels_file.read_text(encoding="utf-8")
    except OSError:
        return ("unrecorded", "")
    seen_services = set()
    in_services = False
    in_rustfs = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            in_services = line.rstrip() == "services:" or line.startswith("services:")
            in_rustfs = False
            continue
        if not in_services:
            continue
        if len(line) > 2 and line[:2] == "  " and not line[2].isspace():
            head = line[2:].split("#", 1)[0].strip()
            if head.endswith(":"):
                name = head[:-1].strip().strip('"').strip("'")
                if name:
                    seen_services.add(name)
                    in_rustfs = name == "rustfs"
                    continue
        if in_rustfs and len(line) > 4 and line[:4] == "    " and not line[4].isspace():
            stripped = line[4:].strip()
            if stripped.startswith("container_name:"):
                raw_val = stripped.partition(":")[2].strip()
                if raw_val.startswith('"'):
                    try:
                        val = str(json.loads(raw_val))
                    except ValueError:
                        val = raw_val.strip('"')
                else:
                    val = raw_val.split("#", 1)[0].strip().strip("'").strip('"')
                clean_val = val.strip()
                if clean_val:
                    return ("set", clean_val)
    if seen_services and "rustfs" not in seen_services:
        return ("absent", "")
    return ("unrecorded", "")


def recorded_rustfs_container_name(secrets_proj_dir):
    """Return recorded rustfs container_name from scope-labels.yml, None if no rustfs service, else ''."""
    status, val = recorded_rustfs_container_status(secrets_proj_dir)
    if status == "set":
        return val
    if status == "absent":
        return None
    return ""


def target_rustfs_container_name(config, orb_project):
    """Return effective target rustfs container_name for Compose config and Orb project, or '' if no rustfs."""
    services = (config or {}).get("services") or {}
    if not isinstance(services.get("rustfs"), dict):
        return ""
    clean_orb = resolve_project_name(cli_project=orb_project)
    custom = _custom_orb_container(config)
    if custom and clean_orb == schema.DEFAULT_PROJECT:
        return custom
    return schema.validate_macos_orb_project(clean_orb)


def recorded_orb_project(secrets_proj_dir):
    """Return recorded effective Orb project comment from scope-labels.yml header, else ''."""
    labels_file = Path(secrets_proj_dir) / "scope-labels.yml"
    try:
        text = labels_file.read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.startswith("#"):
            break
        if stripped.startswith("# mega2-orb-project:"):
            raw = stripped.partition(":")[2].strip()
            if not raw:
                return ""
            try:
                return resolve_project_name(cli_project=raw)
            except ConfigError:
                return ""
    return ""


def _split_cli_flags(items):
    rest = []
    platform = None
    legacy_default = False
    orb_project = None
    source_path = None
    i = 0
    while i < len(items):
        item = items[i]
        if item == "--legacy-default":
            legacy_default = True
            i += 1
            continue
        if item == "--orb-project":
            if i + 1 >= len(items) or not items[i + 1]:
                raise ConfigError("INVALID_VALUE", "Missing value for --orb-project", key="deployment.project_name")
            orb_project = items[i + 1]
            i += 2
            continue
        if item == "--source":
            if i + 1 >= len(items) or not items[i + 1]:
                raise ConfigError("INVALID_VALUE", "Missing value for --source", key="deployment.deploy_dir")
            source_path = items[i + 1]
            i += 2
            continue
        if item == "--platform":
            if i + 1 >= len(items) or not items[i + 1]:
                raise ConfigError("INVALID_VALUE", "Missing value for --platform", key="deployment.platform")
            platform = items[i + 1]
            if platform not in ("macos", "linux"):
                raise ConfigError("INVALID_VALUE", "expected macos or linux", key="deployment.platform")
            i += 2
            continue
        rest.append(item)
        i += 1
    return rest, platform, legacy_default, orb_project, source_path


def _parse_binds(items):
    rest, platform, _legacy_default, _orb_project, _source_path = _split_cli_flags(items)
    binds = []
    dry_run = False
    pending_compose_file = None
    i = 0
    while i < len(rest):
        item = rest[i]
        if item == "--dry-run":
            dry_run = True
            i += 1
            continue
        if item == "--pending-compose-file":
            if i + 1 >= len(rest) or not rest[i + 1]:
                raise ConfigError("INVALID_VALUE", "Missing value for --pending-compose-file", key="deployment.deploy_dir")
            pending_compose_file = rest[i + 1]
            i += 2
            continue
        role, sep, host_path = item.partition("=")
        if not sep or not host_path:
            raise ConfigError("INVALID_VALUE", "expected role=path bind", key=role)
        binds.append({"role": role, "host_path": host_path})
        i += 1
    return binds, dry_run, pending_compose_file, platform


def _parse_resolve_scope_args(argv):
    opts = {
        "cli_dir": os.environ.get("DL_DEPLOY_DIR_CLI") or None,
        "env_dir": os.environ.get("MEGA2_DEPLOY_DIR") or None,
        "cfg_dir": os.environ.get("DL_CONFIGURED_DIR") or None,
        "state_dir": None,
        "cli_project": os.environ.get("DL_PROJECT") or None,
        "cfg_project": os.environ.get("DL_CONFIGURED_PROJECT") or None,
        "cwd": ".",
        "home": os.environ.get("HOME"),
        "nul": False,
    }
    i = 0
    while i < len(argv):
        flag = argv[i]
        if flag == "--nul":
            opts["nul"] = True
            i += 1
            continue
        if flag in ("--cwd", "--home", "--cli-dir", "--env-dir", "--cfg-dir", "--state-dir", "--cli-project", "--cfg-project"):
            if i + 1 >= len(argv):
                raise ConfigError("INVALID_VALUE", f"Missing value for {flag}")
            val = argv[i + 1] or None
            key_map = {
                "--cwd": "cwd",
                "--home": "home",
                "--cli-dir": "cli_dir",
                "--env-dir": "env_dir",
                "--cfg-dir": "cfg_dir",
                "--state-dir": "state_dir",
                "--cli-project": "cli_project",
                "--cfg-project": "cfg_project",
            }
            if flag == "--cwd" and not val:
                val = "."
            opts[key_map[flag]] = val
            i += 2
            continue
        raise SystemExit(f"unknown resolve-scope flag: {flag}")
    return opts


def _load_port_state_document(state, state_json):
    """Load saved_state (`schema_version=1`), full `state_document`, or flat key map into `state` fail-closed."""
    try:
        raw_text = sys.stdin.read() if state_json == "-" else Path(state_json).read_text(encoding="utf-8")
        doc = json.loads(raw_text)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise ConfigError("INVALID_SAVED_STATE", "Port state JSON could not be parsed.") from exc
    schema._assert_json_utf8(doc)
    if not isinstance(doc, dict):
        raise ConfigError("INVALID_SAVED_STATE", "Port state JSON must be an object.")

    if "schema_version" in doc:
        if (
            isinstance(doc.get("schema_version"), bool)
            or doc.get("schema_version") != 1
            or not isinstance(doc.get("values"), dict)
            or not (set(doc) <= {"schema_version", "values"})
        ):
            raise ConfigError("INVALID_SAVED_STATE", "Saved state has an unsupported structure.")
        for key, value in doc["values"].items():
            if key not in schema.OPTIONS or not schema.OPTIONS[key]["persist"]:
                raise ConfigError("UNKNOWN_SAVED_OPTION", "Saved state contains an undeclared or nonpersistent key.", key)
            schema.apply_value(state, key, value, "saved", environ={})
        return

    if "values" in doc:
        values = doc.get("values")
        if not isinstance(values, dict):
            raise ConfigError("INVALID_SAVED_STATE", "Port state JSON 'values' must be an object.")
        has_vstates = "value_states" in doc
        has_prov = "provenance" in doc
        if not has_vstates and not has_prov:
            if not (set(doc) <= {"values"}):
                raise ConfigError("INVALID_SAVED_STATE", "Port state JSON has unexpected top-level keys.")
            for key, value in values.items():
                canon = schema.DEPRECATED_KEY_ALIASES.get(key, key)
                if canon not in schema.OPTIONS:
                    raise ConfigError("UNKNOWN_OPTION", "The option is not declared.", key)
                if schema.OPTIONS[canon]["secret"] and value == schema.REDACTED:
                    continue
                if key in schema.DEPRECATED_KEY_ALIASES and canon in values:
                    continue
                schema.apply_value(state, canon, value, "saved", environ={})
            return

        if not (has_vstates and has_prov):
            raise ConfigError("INVALID_SAVED_STATE", "Port state JSON must include both value_states and provenance.")
        vstates = doc.get("value_states")
        prov = doc.get("provenance")
        if not isinstance(vstates, dict) or not isinstance(prov, dict):
            raise ConfigError("INVALID_SAVED_STATE", "Saved state has an unsupported structure.")
        if set(values) != set(vstates) or set(values) != set(prov):
            raise ConfigError("INVALID_SAVED_STATE", "Port state metadata keys do not match values.")

        for key, value in values.items():
            canon = schema.DEPRECATED_KEY_ALIASES.get(key, key)
            if canon not in schema.OPTIONS:
                raise ConfigError("UNKNOWN_OPTION", "The option is not declared.", key)
            st_val = vstates[key]
            pr_val = prov[key]
            if st_val not in schema.VALUE_STATES:
                raise ConfigError("INVALID_SAVED_STATE", "Saved state contains an invalid value_state.", key)
            if pr_val not in schema.PROVENANCE:
                raise ConfigError("INVALID_SAVED_STATE", "Saved state contains an invalid provenance.", key)
            is_redacted = bool(schema.OPTIONS[canon]["secret"] and value == schema.REDACTED)
            if st_val == "auto":
                if pr_val != "default":
                    raise ConfigError("INVALID_SAVED_STATE", "Auto option must have default provenance.", key)
                if value is not None and not is_redacted:
                    schema.coerce_value(canon, value, environ={})
            elif st_val == "unset":
                if value is not None and not is_redacted:
                    raise ConfigError("INVALID_SAVED_STATE", "Unset option must have null value.", key)
            elif st_val == "explicit-empty":
                if pr_val == "default" or (value != "" and not is_redacted):
                    raise ConfigError("INVALID_SAVED_STATE", "Explicit-empty option has incoherent value or provenance.", key)
            elif st_val == "explicit":
                if pr_val == "default":
                    raise ConfigError("INVALID_SAVED_STATE", "Explicit option cannot have default provenance.", key)

        ssh_alias_keys = ("ports.mega2_ssh", "ports.gateway_ssh", "ssh.port")
        explicit_ssh_ranks = {}
        for ssh_key in ssh_alias_keys:
            if ssh_key in values and vstates[ssh_key] == "explicit":
                explicit_ssh_ranks[ssh_key] = schema._PROVENANCE_RANK.get(prov[ssh_key], 1)
        rank_levels = sorted(set(explicit_ssh_ranks.values()))
        # Preserve relative SSH alias rank while keeping every imported value strictly below new CLI overrides.
        mapped_ssh_prov = {
            k: ("saved", "config", "env")[rank_levels.index(rank)]
            for k, rank in explicit_ssh_ranks.items()
        }

        for key, value in values.items():
            canon = schema.DEPRECATED_KEY_ALIASES.get(key, key)
            if key in schema.DEPRECATED_KEY_ALIASES and canon in values:
                continue
            if schema.OPTIONS[canon]["secret"] and value == schema.REDACTED:
                continue
            if vstates[key] not in ("explicit", "explicit-empty"):
                continue
            target_prov = mapped_ssh_prov.get(canon, "saved")
            schema.apply_value(state, canon, value, target_prov, environ={})
        return

    schema.apply_mapping(state, doc, "saved", environ={})


def _parse_port_cli_state(items, *, base_config=None, allow_prior=False):
    cli_values = {}
    state_json = None
    prior_state_json = None
    include_gateway = False
    quiet = False
    i = 0
    flag_key_map = {
        "--platform": "deployment.platform",
        "--mode": "deployment.mode",
        "--scope": "access.scope",
        "--bind-ip": "access.bind_ip",
        "--ssh-enabled": "ssh.enabled",
    }
    while i < len(items):
        flag = items[i]
        if flag == "--include-gateway":
            include_gateway = True
            i += 1
            continue
        if flag == "--quiet":
            quiet = True
            i += 1
            continue
        if flag == "--state-json":
            if i + 1 >= len(items) or not items[i + 1]:
                raise ConfigError("INVALID_VALUE", "Missing value for --state-json")
            state_json = items[i + 1]
            i += 2
            continue
        if flag == "--prior-state-json":
            if not allow_prior:
                raise ConfigError("INVALID_VALUE", "--prior-state-json is only supported for ports-override.")
            if i + 1 >= len(items) or not items[i + 1]:
                raise ConfigError("INVALID_VALUE", "Missing value for --prior-state-json")
            prior_state_json = items[i + 1]
            i += 2
            continue
        if flag == "--set":
            if i + 1 >= len(items) or "=" not in items[i + 1]:
                raise ConfigError("INVALID_SET", "Expected KEY=VALUE for --set.")
            raw_key, raw_val = items[i + 1].split("=", 1)
            canonical = schema.DEPRECATED_KEY_ALIASES.get(raw_key, raw_key)
            cli_values[canonical] = raw_val
            i += 2
            continue
        if flag in flag_key_map:
            if i + 1 >= len(items) or not items[i + 1]:
                raise ConfigError("INVALID_VALUE", f"Missing value for {flag}", key=flag_key_map[flag])
            cli_values[flag_key_map[flag]] = items[i + 1]
            i += 2
            continue
        raise SystemExit(f"unknown compose_gen port flag: {flag}")

    if state_json == "-" and prior_state_json == "-":
        raise ConfigError("INVALID_VALUE", "Cannot read both --state-json and --prior-state-json from stdin.")

    state = schema._blank_state()
    if state_json is not None:
        _load_port_state_document(state, state_json)
    if cli_values:
        schema.apply_mapping(state, cli_values, "cli", environ={})
    if base_config is not None:
        state = _reconcile_base_platform_and_mode(state, base_config, run_derive=False)
    schema.derive_values(state, environ={})

    prior_state = None
    if prior_state_json is not None:
        prior_state = schema._blank_state()
        _load_port_state_document(prior_state, prior_state_json)
        prior_state = _prepare_prior_state(prior_state, base_config, run_derive=False)
        schema.derive_values(prior_state, environ={})

    return state, include_gateway, quiet, prior_state


def _port_cli_input_paths(base_arg, extra_argv):
    """Collect non-stdin file paths supplied as inputs to ports-override."""
    paths = []
    if base_arg and base_arg != "-":
        paths.append(base_arg)
    i = 0
    while i < len(extra_argv):
        flag = extra_argv[i]
        if flag in ("--state-json", "--prior-state-json") and i + 1 < len(extra_argv):
            val = extra_argv[i + 1]
            if val and val != "-":
                paths.append(val)
            i += 2
            continue
        i += 1
    return paths


def _assert_dest_not_aliasing_inputs(dest_path, input_paths):
    """Reject destinations that resolve to any input file passed to ports-override."""
    dest_resolved = dest_path.resolve()
    for raw_in in input_paths:
        in_path = Path(raw_in)
        try:
            same_resolved = in_path.resolve() == dest_resolved
        except OSError:
            same_resolved = False
        try:
            same_inode = dest_path.exists() and in_path.exists() and os.path.samefile(dest_path, in_path)
        except OSError:
            same_inode = False
        if same_resolved or same_inode:
            raise ConfigError(
                "INVALID_CONFIG",
                f"Output destination {dest_path} must not alias input file {raw_in}.",
            )


def _cli(argv):
    if not argv:
        raise SystemExit("compose_gen command required")
    command = argv[0]
    if command == "labels-override":
        pos, platform, legacy_default, explicit_orb, _source_path = _split_cli_flags(argv[1:])
        if len(pos) == 4:
            config = json.loads(Path(pos[0]).read_text(encoding="utf-8"))
            orb_project = explicit_orb or (schema.DEFAULT_PROJECT if legacy_default else pos[1])
            model = model_from_compose_config(config, pos[1], pos[2], platform=platform, orb_project=orb_project)
            allow_empty_vols = len(model["volumes"]) == 0
            if count_label_gaps(model, allow_empty_volumes=allow_empty_vols) != 0:
                raise ConfigError("LABEL_GAP", "Generated scope label model has gaps or forbidden labels.")
            write_generated(pos[3], emit_model(model), mode=0o600)
            return 0
    if command == "verify-final":
        pos, platform, legacy_default, explicit_orb, source_path = _split_cli_flags(argv[1:])
        if source_path is None and len(pos) == 4:
            source_path = pos.pop()
        if len(pos) == 3:
            config = json.loads(Path(pos[0]).read_text(encoding="utf-8"))
            source = json.loads(Path(source_path).read_text(encoding="utf-8")) if source_path else None
            orb_project = explicit_orb or (schema.DEFAULT_PROJECT if legacy_default else pos[1])
            verify_rendered_config(config, pos[1], pos[2], platform=platform, orb_project=orb_project, source=source)
            return 0
    if command == "recorded-orb-container" and len(argv) == 2:
        status, val = recorded_rustfs_container_status(argv[1])
        sys.stdout.write((f"set:{val}" if status == "set" else status) + "\n")
        return 0
    if command == "recorded-orb-project" and len(argv) == 2:
        sys.stdout.write(recorded_orb_project(argv[1]) + "\n")
        return 0
    if command == "target-orb-container" and len(argv) == 3:
        cfg = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        sys.stdout.write(target_rustfs_container_name(cfg, argv[2]) + "\n")
        return 0
    if command == "source-custom-orb-container" and len(argv) == 2:
        cfg = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        sys.stdout.write((_custom_orb_container(cfg) or "") + "\n")
        return 0
    if command == "validate-scope" and len(argv) >= 3:
        binds, dry_run, pending_compose_file, platform = _parse_binds(argv[3:])
        validate_scope(argv[1], argv[2], binds, dry_run=dry_run, pending_compose_file=pending_compose_file, platform=platform)
        return 0
    if command == "write-scope" and len(argv) >= 3:
        binds, dry_run, pending_compose_file, platform = _parse_binds(argv[3:])
        write_scope(argv[1], argv[2], binds, dry_run=dry_run, pending_compose_file=pending_compose_file, platform=platform)
        return 0
    if command == "paths-overlap" and len(argv) == 3:
        left = _resolve_bind_path(argv[1], "postgres")
        right = _resolve_bind_path(argv[2], "redis")
        return 0 if _paths_overlap(left, right) else 1
    if command == "detect-stack-mode" and len(argv) == 2:
        sys.stdout.write(detect_stack_mode(argv[1]) + "\n")
        return 0
    if command == "validate-ports":
        state, _, quiet, _ = _parse_port_cli_state(argv[1:])
        bindings = schema.validate_port_bindings(state)
        if not quiet:
            sys.stdout.write(json.dumps({"bindings": bindings}, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        return 0
    if command == "ports-override" and len(argv) >= 3:
        base_arg = argv[1]
        dest_arg = argv[2]
        if base_arg == "-":
            config = None
        else:
            try:
                config = json.loads(Path(base_arg).read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
                raise ConfigError("INVALID_CONFIG", "Base Compose JSON could not be parsed.") from exc
            _validate_base_compose_config(config)
        state, include_gateway, _, prior_state = _parse_port_cli_state(argv[3:], base_config=config, allow_prior=True)
        rendered = render_ports_override(state, config=config, include_gateway=include_gateway, prior_state=prior_state)
        dest_path = assert_writable_output(dest_arg)
        _assert_dest_not_aliasing_inputs(dest_path, _port_cli_input_paths(base_arg, argv[3:]))
        parent = dest_path.parent
        if not rendered and not parent.exists():
            sys.stdout.write("unchanged\n")
            return 0
        if rendered and not parent.exists():
            try:
                parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            except OSError as exc:
                raise ConfigError(
                    "BIND_PATH_UNCREATABLE",
                    f"Cannot create parent directory {parent}: {exc}",
                ) from exc
        try:
            parent_st = os.lstat(parent)
        except OSError as exc:
            raise ConfigError(
                "BIND_PATH_UNCREATABLE",
                f"Cannot inspect parent directory {parent}: {exc}",
            ) from exc
        if not stat.S_ISDIR(parent_st.st_mode):
            raise ConfigError(
                "BIND_PATH_UNCREATABLE",
                f"Parent path {parent} is not a directory.",
            )
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
        except OSError as exc:
            raise ConfigError(
                "BIND_PATH_UNCREATABLE",
                f"Cannot open parent directory {parent}: {exc}",
            ) from exc
        fcntl.flock(dir_fd, fcntl.LOCK_EX)
        try:
            try:
                dest_st = os.lstat(dest_path)
            except FileNotFoundError:
                dest_st = None
            except OSError as exc:
                raise ConfigError(
                    "BIND_PATH_UNCREATABLE",
                    f"Cannot inspect override destination {dest_path}: {exc}",
                ) from exc
            is_file = False
            existing = None
            is_empty_file = False
            if dest_st is not None:
                if stat.S_ISLNK(dest_st.st_mode):
                    raise ConfigError(
                        "UNSAFE_PATH",
                        f"Refusing to access override destination through a symlink: {dest_path}.",
                    )
                if not stat.S_ISREG(dest_st.st_mode):
                    raise ConfigError(
                        "INVALID_CONFIG",
                        f"Override destination {dest_path} must be a regular file.",
                    )
                is_file = True
                read_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                rfd = -1
                try:
                    rfd = os.open(dest_path, read_flags)
                    fd_st = os.fstat(rfd)
                    if not stat.S_ISREG(fd_st.st_mode):
                        raise ConfigError(
                            "INVALID_CONFIG",
                            f"Override destination {dest_path} must be a regular file.",
                        )
                    chunks = []
                    while True:
                        chunk = os.read(rfd, 65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    existing_bytes = b"".join(chunks)
                except OSError as exc:
                    raise ConfigError(
                        "BIND_PATH_UNCREATABLE",
                        f"Cannot read existing override destination {dest_path}: {exc}",
                    ) from exc
                finally:
                    if rfd >= 0:
                        os.close(rfd)
                is_empty_file = len(existing_bytes) == 0
                try:
                    existing = existing_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    existing = None
            is_owned_ports = (existing is not None) and (
                existing.startswith(_PORTS_OVERRIDE_HEADER) or _is_legacy_ports_override_content(existing)
            )
            is_other_generated = (
                (existing is not None)
                and existing.startswith(_GENERATED_OVERRIDE_HEADER)
                and not is_owned_ports
            )
            if is_other_generated:
                raise ConfigError(
                    "INVALID_CONFIG",
                    f"Refusing to overwrite non-ports generated deploy-local override file {dest_path}; use a dedicated output path for ports-override.",
                )
            if not rendered:
                if is_file and is_owned_ports and existing != _EMPTY_PORTS_OVERRIDE:
                    write_generated(dest_arg, _EMPTY_PORTS_OVERRIDE, mode=0o600)
                    sys.stdout.write("changed\n")
                    return 0
                sys.stdout.write("unchanged\n")
                return 0
            if is_file and not is_empty_file and not is_owned_ports:
                raise ConfigError(
                    "INVALID_CONFIG",
                    f"Refusing to overwrite unrecognized existing file {dest_path}; remove it or choose a dedicated output path for ports-override.",
                )
            write_generated(dest_arg, rendered, mode=0o600)
            sys.stdout.write("changed\n")
            return 0
        finally:
            try:
                fcntl.flock(dir_fd, fcntl.LOCK_UN)
            finally:
                os.close(dir_fd)
    if command == "resolve-scope":
        opts = _parse_resolve_scope_args(argv[1:])
        environ = {}
        if opts["env_dir"] is not None:
            environ["MEGA2_DEPLOY_DIR"] = opts["env_dir"]
        if opts["home"] is not None:
            environ["HOME"] = opts["home"]
        resolved = resolve_scope(
            cli_project=opts["cli_project"],
            configured_project=opts["cfg_project"],
            cli_dir=opts["cli_dir"],
            environ=environ,
            configured_dir=opts["cfg_dir"],
            state_dir=opts["state_dir"],
            cwd=opts["cwd"],
            home=opts["home"],
        )
        if opts["nul"]:
            pairs = (
                ("DEPLOY_DIR", resolved["deploy_dir"]),
                ("PROJECT", resolved["project"]),
                ("AUTHORITY_ROOT", resolved["authority_root"]),
                ("DL06_SCOPE_SOURCE", resolved["source"]),
                ("DL06_PROJECT_SOURCE", resolved["project_source"]),
            )
            sys.stdout.buffer.write(
                b"".join(f"{k}\0{v}\0".encode("utf-8") for k, v in pairs)
            )
        else:
            sys.stdout.write(
                (
                    "DEPLOY_DIR={deploy_dir}\n"
                    "PROJECT={project}\n"
                    "AUTHORITY_ROOT={authority_root}\n"
                    "DL06_SCOPE_SOURCE={source}\n"
                    "DL06_PROJECT_SOURCE={project_source}\n"
                ).format(**resolved)
            )
        return 0
    raise SystemExit("unknown compose_gen command")


if __name__ == "__main__":
    try:
        raise SystemExit(_cli(sys.argv[1:]))
    except ConfigError as exc:
        sys.stderr.write(json.dumps(exc.as_dict(), ensure_ascii=False, sort_keys=True) + "\n")
        raise SystemExit(2)
