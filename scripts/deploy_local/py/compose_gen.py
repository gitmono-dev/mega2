"""Project scope, pre-manifest labels, bind ownership, and the Orb DNS probe."""

from __future__ import annotations

import base64
import collections
import copy
import errno
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import posixpath
import re
import shlex
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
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
    "mega2-data-migrate",
    "mega2-snowflake-cutover",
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
    ("mega2-snowflake-cutover", "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"),
    ("mega2-snowflake-cutover", "MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"),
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


def _is_external_resource(resource):
    """Return True when a Compose network or volume entry declares `external: true`."""
    if not isinstance(resource, dict):
        return False
    ext = resource.get("external")
    return ext is True or (isinstance(ext, dict) and bool(ext))


def stamp_labels(model, project, authority_root):
    """Stamp pre-manifest scope labels on services, managed networks, and managed volumes."""
    labels = scope_labels(project, authority_root)
    for col_name in ("services", "networks", "volumes"):
        collection = model[col_name]
        for resource in collection.values():
            if col_name != "services" and _is_external_resource(resource):
                continue
            current = resource.setdefault("labels", {})
            for existing_key in [k for k in current if _is_forbidden_label(k)]:
                current.pop(existing_key, None)
            current.update(labels)
    return model


def count_label_gaps(
    model,
    allow_empty_volumes=False,
    expected_project=None,
    expected_authority_root=None,
    allow_empty_networks=False,
):
    """Count missing/mismatched scope labels, forbidden pre-manifest labels, or empty collections."""
    gaps = 0
    if not model.get("services"):
        gaps += 1
    if not allow_empty_networks and not model.get("networks"):
        gaps += 1
    if not allow_empty_volumes and not model.get("volumes"):
        gaps += 1
    for col_name in ("services", "networks", "volumes"):
        collection = model.get(col_name) or {}
        for resource in collection.values():
            labels = _labels_as_dict((resource or {}).get("labels"))
            for key in labels:
                if _is_forbidden_label(key):
                    gaps += 1
            if col_name != "services" and _is_external_resource(resource):
                continue
            for key in schema.SCOPE_LABELS:
                val = labels.get(key)
                if not val:
                    gaps += 1
                elif key == "com.mega2.project" and expected_project is not None and val != expected_project:
                    gaps += 1
                elif key == "com.mega2.authority_root" and expected_authority_root is not None and val != expected_authority_root:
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

ONESHOT = "website-db-init"
_ONESHOT_SERVICES = frozenset(("website-db-init", "mega2-data-migrate", "mega2-snowflake-cutover"))
CANONICAL_IMAGES = {
    "mega2": "images.mega2",
    "mega2-data-migrate": "images.mega2",
    "mega2-snowflake-cutover": "images.mega2",
    "postgres": "images.postgres",
    "redis": "images.redis",
    "rustfs": "images.rustfs",
    "rustfs-init": "images.rustfs_init",
    "megaui-next": "images.megaui_next",
    "megaui-collab": "images.megaui_collab",
    "website-db-init": "images.website_db_init",
    "nginx": "images.nginx",
}


def rewrite_image_tag(ref, tag):
    """Rewrite the tag component of an image ref while preserving registry host:port and path."""
    text = ref.split("@", 1)[0]
    if "/" in text:
        prefix, name = text.rsplit("/", 1)
        prefix += "/"
    else:
        prefix, name = "", text
    base_name = name.split(":", 1)[0]
    return f"{prefix}{base_name}:{tag}"


def _base_service_image(config, service):
    """Return a non-empty base Compose image string for `service`, if present."""
    if not isinstance(config, dict):
        return None
    services = config.get("services")
    if isinstance(services, dict):
        svc = services.get(service)
        if isinstance(svc, dict):
            img = svc.get("image")
            if isinstance(img, str) and img:
                return img
    if service == "nginx":
        gw = config.get("x-mega-gateway")
        if isinstance(gw, dict):
            img = gw.get("image")
            if isinstance(img, str) and img:
                return img
    return None


def _resolve_service_image(state, service, key, *, config=None, use_tag=False, tag=None):
    """Resolve effective image ref for one service, preserving base images for default provenance."""
    values = state["values"]
    states = state["value_states"]
    provenance = state.get("provenance") if isinstance(state.get("provenance"), dict) else {}
    if key not in values or values[key] is None:
        raise ConfigError(
            "INVALID_SAVED_STATE",
            f"State is missing required key {key!r}.",
            key=key,
        )
    is_default = (
        provenance.get(key, "default") == "default"
        and states.get(key) not in ("explicit", "explicit-empty")
    )
    base_img = _base_service_image(config, service) if is_default else None
    raw_ref = base_img if base_img is not None else values[key]
    ref = schema.coerce_value(key, raw_ref)
    if use_tag:
        ref = rewrite_image_tag(ref, tag)
    schema._reject_control(key, ref)
    schema._validate_utf8_string(key, ref)
    return ref


def apply_images(model, state, config=None):
    """Inject image, pull_policy, and restart policy onto rendered services."""
    if not isinstance(state, dict) or not isinstance(state.get("values"), dict):
        raise ConfigError("INVALID_SAVED_STATE", "State is missing values mapping.")
    if not isinstance(state.get("value_states"), dict):
        raise ConfigError("INVALID_SAVED_STATE", "State is missing value_states mapping.")
    values = state["values"]
    states = state["value_states"]
    if "images.pull_policy" not in values or values["images.pull_policy"] is None:
        raise ConfigError(
            "INVALID_SAVED_STATE",
            "State is missing required key 'images.pull_policy'.",
            key="images.pull_policy",
        )
    policy = schema.coerce_value("images.pull_policy", values["images.pull_policy"])
    restart = schema.resolve_restart_policy(state)
    tag = values.get("images.tag")
    use_tag = states.get("images.tag") in ("explicit", "explicit-empty") and bool(tag)
    if use_tag:
        tag = schema.coerce_value("images.tag", tag)
    for service, key in CANONICAL_IMAGES.items():
        if service not in model["services"]:
            continue
        ref = _resolve_service_image(
            state,
            service,
            key,
            config=config,
            use_tag=use_tag,
            tag=tag,
        )
        body = model["services"][service]
        body["image"] = ref
        body["pull_policy"] = policy
        body["restart"] = "no" if service in _ONESHOT_SERVICES else restart
    return model


def _load_base_config_json(path):
    text = Path(path).read_text(encoding="utf-8")
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise ConfigError("INVALID_CONFIG", f"Base Compose JSON {path!r} is not valid JSON.") from exc
    _validate_base_compose_config(doc)
    return doc


def build_image_only_model(state, include_gateway=None):
    """Assemble a Compose override model containing only service image/pull_policy/restart fields."""
    if not isinstance(state, dict) or not isinstance(state.get("values"), dict):
        raise ConfigError("INVALID_SAVED_STATE", "State is missing values mapping.")
    values = state["values"]
    for req_key in ("deployment.project_name", "deployment.mode", "deployment.platform", "deployment.deploy_dir"):
        if req_key not in values or not values[req_key]:
            raise ConfigError("INVALID_SAVED_STATE", f"State is missing required key {req_key!r}.", key=req_key)
    mode = values["deployment.mode"]
    if mode not in SERVICES:
        raise ConfigError("INVALID_VALUE", "expected storage-only or megaui", key="deployment.mode")
    scope = values.get("access.scope") or "local"
    bindings = schema.validate_port_bindings(state)
    eff_include_gateway = (scope == "external") if include_gateway is None else bool(include_gateway)
    services = {name: {} for name in SERVICES[mode]}
    if eff_include_gateway and any(b["active"] and b["service"] == "nginx" for b in bindings):
        services.setdefault("nginx", {})
    return {"services": services}


def build_model(state, config=None, include_gateway=None):
    """Assemble the complete DLWB Compose override model (scope labels, ports, gateway)."""
    if not isinstance(state, dict) or not isinstance(state.get("values"), dict):
        raise ConfigError("INVALID_SAVED_STATE", "State is missing values mapping.")
    values = state["values"]
    for req_key in ("deployment.project_name", "deployment.mode", "deployment.platform", "deployment.deploy_dir"):
        if req_key not in values or not values[req_key]:
            raise ConfigError("INVALID_SAVED_STATE", f"State is missing required key {req_key!r}.", key=req_key)
    project = values["deployment.project_name"]
    mode = values["deployment.mode"]
    platform = values["deployment.platform"]
    deploy_dir = values["deployment.deploy_dir"]
    scope = values.get("access.scope") or "local"
    authority = os.path.join(deploy_dir, "secrets", project)
    model = base_model(project, authority, mode)
    bindings = schema.validate_port_bindings(state)
    eff_include_gateway = (scope == "external") if include_gateway is None else bool(include_gateway)
    if eff_include_gateway and any(b["active"] and b["service"] == "nginx" for b in bindings):
        model["services"].setdefault("nginx", {})
    ports_model = ports_override_model(state, config=config, include_gateway=eff_include_gateway)
    for svc_name, svc_body in (ports_model.get("services") or {}).items():
        if svc_name not in model["services"] and svc_name != "nginx":
            continue
        target = model["services"].setdefault(svc_name, {})
        for field in ("ports_override", "command", "environment", "healthcheck_test"):
            if field in svc_body:
                target[field] = copy.deepcopy(svc_body[field])
    if config is not None:
        apply_macos_orb_isolation(model, config, project, platform=platform)
    stamp_labels(model, project, authority)
    return model


def render_state(state, config=None, include_gateway=None, *, images_only=False):
    """Render the DLWB Compose override YAML (full model or image/pull/restart fields only)."""
    if images_only:
        model = build_image_only_model(state, include_gateway=include_gateway)
        # apply_stack publishes this layer without ports; wave1d switches still
        # have to reach mega2, so reuse the same feature overlay as build_model.
        model = _wave1d_overlay_feature_model(model, state)
    else:
        model = build_model(state, config=config, include_gateway=include_gateway)
    apply_images(model, state, config=config)
    return emit_model(model)


def commit_images(state, dest, updates=None, *, config=None, images_only=False, dest_ephemeral=False):
    """Reject bad image references and invalid Feishu state before any file is created."""
    try:
        assert_writable_output(dest)
        coerced = [
            (key, schema.coerce_value(key, value, schema=schema.OPTIONS))
            for key, value in (updates or [])
        ]
        for key, value in coerced:
            schema.apply_value(state, key, value, "cli", schema=schema.OPTIONS)
        if coerced:
            schema.derive_values(state, environ={})
        else:
            schema.dl28_validate_feishu_credentials(state)
        rc, info = _dl28_commit_rendered(
            state,
            dest,
            config=config,
            images_only=images_only,
            dest_ephemeral=dest_ephemeral,
        )
        if rc != 0:
            return rc, info.get("error")
    except ConfigError as exc:
        return 2, exc
    return 0, None


def prepare_dlwb_override(
    state,
    dest,
    *,
    probe_ports=True,
    exempt_project=None,
    authority_root=None,
    updates=None,
    config=None,
    images_only=False,
    dest_ephemeral=False,
    otp_meta_out=None,
    expect_pre_sha=None,
):
    """Validate state, optionally probe active host ports, and atomically write the override."""
    try:
        if dest:
            assert_writable_output(dest)
        if otp_meta_out:
            assert_writable_output(otp_meta_out)
        applied = False
        for key, value in updates or []:
            coerced = schema.coerce_value(key, value, schema=schema.OPTIONS)
            schema.apply_value(state, key, coerced, "cli", schema=schema.OPTIONS)
            applied = True
        if applied:
            schema.derive_values(state, environ={})
        else:
            schema.dl28_validate_feishu_credentials(state)
        if probe_ports:
            res = probe_active_ports(
                state,
                config=config,
                project=exempt_project,
                authority_root=authority_root,
            )
            if not res["ok"]:
                parts = [
                    f"{item['key']} on {item['bind_ip']}:{item['port']}"
                    for item in res["conflicts"]
                ]
                raise ConfigError(
                    "PORT_IN_USE",
                    "Active host port conflict: " + "; ".join(parts) + ".",
                    key=res["conflicts"][0]["key"],
                    details={"conflicts": res["conflicts"], "probes": res["probes"]},
                )
        return _dl28_commit_rendered(
            state,
            dest,
            config=config,
            images_only=images_only,
            dest_ephemeral=dest_ephemeral,
            otp_meta_out=otp_meta_out,
            expect_pre_sha=expect_pre_sha,
        )
    except ConfigError as exc:
        return 2, {"message": exc.message, "error": exc, "keys": [exc.key] if exc.key else []}


def _parse_rendered_override_services(text):
    """Parse service blocks emitted by `emit_model` for structural per-service verification."""
    services = {}
    in_services = False
    current = None
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()
        if indent == 0:
            in_services = line == "services:"
            current = None
            continue
        if not in_services:
            continue
        if indent == 2 and line.endswith(":"):
            current = line[:-1]
            services[current] = {"has_ports_override": False}
            continue
        if current is None or indent != 4:
            continue
        if line.startswith("ports: !override"):
            services[current]["has_ports_override"] = True
            continue
        if ":" in line:
            field, raw_val = line.split(":", 1)
            val = raw_val.strip()
            if val.startswith('"') and val.endswith('"'):
                try:
                    val = json.loads(val)
                except ValueError:
                    pass
            services[current][field.strip()] = val
    return services


def verify_images_override(state, override_path, *, config=None, images_only=False):
    """Structurally verify every service block in the rendered override matches resolved state."""
    text = Path(override_path).read_text(encoding="utf-8")
    parsed = _parse_rendered_override_services(text)
    if images_only:
        expected_model = build_image_only_model(state)
    else:
        expected_model = build_model(state, config=config)
    apply_images(expected_model, state, config=config)
    expected_services = expected_model["services"]
    if set(parsed) != set(expected_services):
        missing = sorted(set(expected_services) - set(parsed))
        extra = sorted(set(parsed) - set(expected_services))
        raise ConfigError(
            "WAVE1B_IMAGE_OVERRIDE_MISMATCH",
            f"Rendered override service set mismatch (missing={missing}, extra={extra}).",
        )
    for svc_name, exp_body in expected_services.items():
        got = parsed[svc_name]
        if got.get("restart") != exp_body["restart"]:
            raise ConfigError(
                "WAVE1B_RESTART_POLICY_MISSING",
                f"Service {svc_name!r} expected restart {exp_body['restart']!r}, got {got.get('restart')!r}.",
                key="runtime.restart_policy",
            )
        if got.get("pull_policy") != exp_body["pull_policy"]:
            raise ConfigError(
                "WAVE1B_IMAGE_OVERRIDE_MISMATCH",
                f"Service {svc_name!r} expected pull_policy {exp_body['pull_policy']!r}, got {got.get('pull_policy')!r}.",
                key="images.pull_policy",
            )
        if got.get("image") != exp_body["image"]:
            raise ConfigError(
                "WAVE1B_IMAGE_OVERRIDE_MISMATCH",
                f"Service {svc_name!r} expected image {exp_body['image']!r}, got {got.get('image')!r}.",
                key=CANONICAL_IMAGES.get(svc_name),
            )
        if images_only and got.get("has_ports_override"):
            raise ConfigError(
                "WAVE1B_IMAGE_OVERRIDE_MISMATCH",
                f"Service {svc_name!r} unexpectedly emitted ports: !override in images-only layer.",
            )
        if not images_only and "ports_override" in exp_body and not got.get("has_ports_override"):
            raise ConfigError(
                "WAVE1B_PORTS_FRAGMENT_MISSING",
                f"Service {svc_name!r} is missing ports: !override.",
            )
    return True


_DLWB_ENV_PORT_MAP = (
    ("DL_PORT_MEGA2", "ports.mega2_http"),
    ("DL_PORT_WEB", "ports.web"),
    ("DL_PORT_COLLAB", "ports.collab"),
    ("DL_PORT_POSTGRES", "ports.postgres"),
    ("DL_PORT_REDIS", "ports.redis"),
    ("DL_PORT_RUSTFS", "ports.rustfs_api"),
    ("DL_PORT_SSH", "ports.mega2_ssh"),
    ("DL_PORT_GW_WEB", "ports.gateway_web"),
    ("DL_PORT_GW_GIT", "ports.gateway_git"),
    ("DL_PORT_GW_OBJECT", "ports.gateway_object"),
    ("DL_PORT_GW_SSH", "ports.gateway_ssh"),
)
_DLWB_ENV_IMAGE_MAP = (
    (("DL_IMAGE_MEGA2", "IMAGE_MEGA2"), "images.mega2"),
    (("DL_IMAGE_WEB", "IMAGE_WEB"), "images.megaui_next"),
    (("DL_IMAGE_DBINIT", "IMAGE_DBINIT"), "images.website_db_init"),
    (("DL_IMAGE_COLLAB", "IMAGE_COLLAB"), "images.megaui_collab"),
    (("DL_IMAGE_POSTGRES",), "images.postgres"),
    (("DL_IMAGE_REDIS",), "images.redis"),
    (("DL_IMAGE_RUSTFS",), "images.rustfs"),
    (("DL_IMAGE_RUSTFS_INIT",), "images.rustfs_init"),
    (("DL_IMAGE_NGINX", "DL_IMAGE_GATEWAY", "GATEWAY_IMAGE"), "images.nginx"),
)

_DL28_WIZARD_MAP = (
    ("DL_SITE_NAME", "megaui.site_name"),
    ("DL_ADMIN_EMAILS", "megaui.admin_emails"),
    ("DL_EMAIL_PROVIDER", "megaui.email_provider"),
    ("DL_EMAIL_FROM", "megaui.email_from"),
    ("DL_SMTP_HOST", "megaui.smtp_host"),
    ("DL_SMTP_USER", "megaui.smtp_user"),
    ("DL_SMTP_PASS", "megaui.smtp_password"),
    ("DL_RESEND_KEY", "megaui.resend_key"),
    ("DL_GOOGLE_ID", "megaui.google_id"),
    ("DL_GOOGLE_SECRET", "megaui.google_secret"),
    ("DL_GITHUB_ID", "megaui.github_id"),
    ("DL_GITHUB_SECRET", "megaui.github_secret"),
    ("DL_AI_BASE", "ai.base_url"),
    ("DL_AI_KEY", "ai.api_key"),
    ("DL_AI_MODEL", "ai.model"),
    ("DL_FEISHU_APP_ID", "megaui.feishu.app_id"),
    ("DL_FEISHU_APP_SECRET", "megaui.feishu.app_secret"),
    ("DL_FEISHU_OTP_KEY", "megaui.feishu.otp_hmac_key"),
)
_DL28_SAVED_FEISHU_MAP = (
    ("DL_SAVED_FEISHU_APP_ID", "megaui.feishu.app_id"),
    ("DL_SAVED_FEISHU_APP_SECRET", "megaui.feishu.app_secret"),
    ("DL_SAVED_FEISHU_OTP_KEY", "megaui.feishu.otp_hmac_key"),
    ("DL_SAVED_SITE_NAME", "megaui.site_name"),
    ("DL_SAVED_EMAIL_PROVIDER", "megaui.email_provider"),
    ("DL_SAVED_EMAIL_FROM", "megaui.email_from"),
    ("DL_SAVED_ADMIN_EMAILS", "megaui.admin_emails"),
    ("DL_SAVED_SMTP_HOST", "megaui.smtp_host"),
    ("DL_SAVED_SMTP_PORT", "megaui.smtp_port"),
    ("DL_SAVED_SMTP_USER", "megaui.smtp_user"),
    ("DL_SAVED_SMTP_PASS", "megaui.smtp_password"),
    ("DL_SAVED_RESEND_KEY", "megaui.resend_key"),
    ("DL_SAVED_GOOGLE_ID", "megaui.google_id"),
    ("DL_SAVED_GOOGLE_SECRET", "megaui.google_secret"),
    ("DL_SAVED_GITHUB_ID", "megaui.github_id"),
    ("DL_SAVED_GITHUB_SECRET", "megaui.github_secret"),
    ("DL_SAVED_AI_BASE", "ai.base_url"),
    ("DL_SAVED_AI_KEY", "ai.api_key"),
    ("DL_SAVED_AI_MODEL", "ai.model"),
)


def _dl28_apply_wizard_edits(env, tui_values):
    """Apply explicit wizard edits, including clearing fields and dependent credentials."""
    reset_smtp_port = False
    if env.get("DL28_WIZARD_SITE_NAME_EDITED") == "1":
        tui_values["megaui.site_name"] = env.get("DL_SITE_NAME") or ""
    if env.get("DL28_WIZARD_ADMIN_EMAILS_EDITED") == "1":
        tui_values["megaui.admin_emails"] = env.get("DL_ADMIN_EMAILS") or ""
    if env.get("DL28_WIZARD_GOOGLE_EDITED") == "1":
        gid = env.get("DL_GOOGLE_ID") or ""
        if not gid.strip():
            tui_values["megaui.google_id"] = ""
            tui_values["megaui.google_secret"] = ""
        else:
            tui_values["megaui.google_id"] = gid
            tui_values["megaui.google_secret"] = env.get("DL_GOOGLE_SECRET") or ""
    if env.get("DL28_WIZARD_GITHUB_EDITED") == "1":
        ghid = env.get("DL_GITHUB_ID") or ""
        if not ghid.strip():
            tui_values["megaui.github_id"] = ""
            tui_values["megaui.github_secret"] = ""
        else:
            tui_values["megaui.github_id"] = ghid
            tui_values["megaui.github_secret"] = env.get("DL_GITHUB_SECRET") or ""
    if env.get("DL28_WIZARD_AI_EDITED") == "1":
        ai_base = env.get("DL_AI_BASE") or ""
        if not ai_base.strip():
            tui_values["ai.base_url"] = ""
            tui_values["ai.api_key"] = ""
            tui_values["ai.model"] = ""
        else:
            tui_values["ai.base_url"] = ai_base
            tui_values["ai.api_key"] = env.get("DL_AI_KEY") or ""
            tui_values["ai.model"] = env.get("DL_AI_MODEL") or ""
    if env.get("DL28_WIZARD_EMAIL_EDITED") == "1":
        provider = (env.get("DL_EMAIL_PROVIDER") or "").strip()
        if provider:
            tui_values["megaui.email_provider"] = provider
        tui_values["megaui.email_from"] = env.get("DL_EMAIL_FROM") or ""
        smtp_port = (env.get("DL_SMTP_PORT") or "").strip()
        if provider == "test":
            tui_values["megaui.smtp_host"] = ""
            tui_values["megaui.smtp_user"] = ""
            tui_values["megaui.smtp_password"] = ""
            tui_values["megaui.resend_key"] = ""
            reset_smtp_port = True
        elif provider == "smtp":
            tui_values["megaui.resend_key"] = ""
            tui_values["megaui.smtp_host"] = env.get("DL_SMTP_HOST") or ""
            smtp_user = env.get("DL_SMTP_USER") or ""
            tui_values["megaui.smtp_user"] = smtp_user
            tui_values["megaui.smtp_password"] = (env.get("DL_SMTP_PASS") or "") if smtp_user.strip() else ""
            if not smtp_port:
                reset_smtp_port = True
        elif provider == "resend":
            tui_values["megaui.smtp_host"] = ""
            tui_values["megaui.smtp_user"] = ""
            tui_values["megaui.smtp_password"] = ""
            tui_values["megaui.resend_key"] = env.get("DL_RESEND_KEY") or ""
            reset_smtp_port = True
    return reset_smtp_port


def _dl28_apply_cli_ops_to_state(state, cli_ops, env, config_loader, *, require_external_secrets=False):
    for op, item in cli_ops:
        if op == "set":
            config_loader.apply_set(state, item, environ=env)
        elif op == "unset":
            config_loader.apply_unset(state, item, environ=env, require_external_secrets=require_external_secrets)
        elif op == "cli_flag":
            schema.apply_value(state, schema.DEPRECATED_KEY_ALIASES.get(item[0], item[0]), item[1], "cli", environ=env)
        elif op == "secret-file":
            key, _ = config_loader._secret_key(item)
            schema.apply_value(state, key, config_loader.read_secret_file(item, environ=env), "secret-file", environ=env)
        elif op == "secret-fd":
            key, _ = config_loader._secret_key(item)
            schema.apply_value(state, key, config_loader.read_secret_fd(item), "secret-fd", environ=env)
        else:
            raise schema.ConfigError("INVALID_SET", "Unknown CLI override operation.")


def state_from_env(environ, *, config_path=None, config_values=None, cli_ops=(), state_json=None, require_external_secrets=False):
    """Build resolved option-schema state from saved state, --config, env, --set, and wizard selections."""
    from deploy_local.py import config_loader

    env = os.environ if environ is None else environ
    eff_config_path = config_path if config_path is not None else ((env.get("DL_CONFIG_FILE") or env.get("MEGA2_CONFIG") or "").strip() or None)
    eff_cli_ops = list(cli_ops or ())
    raw_ops_json = (env.get("DL_SET_OPS_JSON") or "").strip()
    if raw_ops_json:
        try:
            extra_ops = json.loads(raw_ops_json)
        except ValueError as exc:
            raise ConfigError("INVALID_CONFIG", "Invalid DL_SET_OPS_JSON payload.") from exc
        if not isinstance(extra_ops, list):
            raise ConfigError("INVALID_CONFIG", "DL_SET_OPS_JSON must be a JSON list.")
        for item in extra_ops:
            if not isinstance(item, list) or len(item) != 2 or item[0] not in ("set", "unset"):
                raise ConfigError("INVALID_CONFIG", "Invalid entry in DL_SET_OPS_JSON.")
            eff_cli_ops.append((item[0], item[1]))

    tui_values = {}
    mode = (env.get("DL_MODE") or "").strip()
    if mode == "storage":
        tui_values["deployment.mode"] = "storage-only"
    elif mode:
        tui_values["deployment.mode"] = mode
    platform = (env.get("DL_PLATFORM") or "").strip()
    if platform:
        tui_values["deployment.platform"] = platform
    project = (env.get("DL_PROJECT") or env.get("DL_CONFIGURED_PROJECT") or "").strip()
    if project:
        tui_values["deployment.project_name"] = project
    deploy_dir = (env.get("DL_DEPLOY_DIR_CLI") or "").strip()
    if deploy_dir:
        tui_values["deployment.deploy_dir"] = deploy_dir
    access = (env.get("DL_ACCESS") or "").strip()
    if access:
        tui_values["access.scope"] = access
    bind_ip = (env.get("DL_BIND_IP") or "").strip()
    if bind_ip:
        tui_values["access.bind_ip"] = bind_ip
    domain = (env.get("DL_DOMAIN") or "").strip()
    if domain:
        tui_values["access.domain"] = domain
    ssh_enabled = (env.get("DL_SSH_ENABLED") or "").strip().lower()
    if ssh_enabled in ("true", "false"):
        tui_values["ssh.enabled"] = ssh_enabled == "true"
    oci_enabled = env.get("DL_OCI_ENABLED")
    if oci_enabled is not None and oci_enabled != "":
        tui_values["oci.enabled"] = oci_enabled
    artifacts_enabled = env.get("DL_ARTIFACTS_ENABLED")
    if artifacts_enabled is not None and artifacts_enabled != "":
        tui_values["artifacts.enabled"] = artifacts_enabled
    oci_max_upload = (env.get("DL_OCI_MAX_UPLOAD") or "").strip()
    if oci_max_upload:
        tui_values["oci.max_upload_chunk_bytes"] = oci_max_upload
    for variable, key in _DLWB_ENV_PORT_MAP:
        raw = (env.get(variable) or "").strip()
        if raw:
            tui_values[key] = raw
    for var_names, key in _DLWB_ENV_IMAGE_MAP:
        for var_name in var_names:
            raw = env.get(var_name)
            if raw is not None and raw != "":
                if var_name in ("IMAGE_MEGA2", "IMAGE_WEB", "IMAGE_DBINIT", "IMAGE_COLLAB", "GATEWAY_IMAGE") and raw == schema.OPTIONS[key]["default"]:
                    continue
                schema._reject_control(key, raw)
                schema._validate_utf8_string(key, raw)
                tui_values[key] = raw
                break
    raw_tag = env.get("DL_IMAGE_TAG")
    if raw_tag is not None and raw_tag != "":
        schema._reject_control("images.tag", raw_tag)
        schema._validate_utf8_string("images.tag", raw_tag)
        tui_values["images.tag"] = raw_tag
    for var_name in ("DL_PULL_POLICY", "DEPLOY_PULL_POLICY"):
        raw_pull = env.get(var_name)
        if raw_pull is not None and raw_pull != "":
            schema._reject_control("images.pull_policy", raw_pull)
            schema._validate_utf8_string("images.pull_policy", raw_pull)
            tui_values["images.pull_policy"] = raw_pull
            break
    raw_restart = env.get("DL_RESTART_POLICY")
    if raw_restart is not None and raw_restart != "":
        schema._reject_control("runtime.restart_policy", raw_restart)
        schema._validate_utf8_string("runtime.restart_policy", raw_restart)
        tui_values["runtime.restart_policy"] = raw_restart
    for variable, key in _DL28_WIZARD_MAP:
        raw = env.get(variable)
        if raw is not None and raw != "":
            tui_values[key] = raw
    smtp_port = (env.get("DL_SMTP_PORT") or "").strip()
    if smtp_port:
        tui_values["megaui.smtp_port"] = smtp_port
    reset_smtp_port = _dl28_apply_wizard_edits(env, tui_values)
    feishu_enabled = (env.get("DL_FEISHU_ENABLED") or "").strip().lower()
    if feishu_enabled in ("1", "true", "yes", "on", "0", "false", "no", "off"):
        tui_values["megaui.feishu.enabled"] = feishu_enabled in ("1", "true", "yes", "on")
    saved_feishu = {}
    for variable, key in _DL28_SAVED_FEISHU_MAP:
        raw = env.get(variable)
        if raw is not None and raw != "":
            saved_feishu[key] = raw

    prior_saved_observed = False
    if state_json is not None:
        state = schema._blank_state()
        _load_port_state_document(state, state_json, preserve_provenance=True)
        prior_saved_observed = bool(state.get("_dl08_prior_saved"))
        for key, raw in saved_feishu.items():
            if state["value_states"].get(key) not in ("explicit", "explicit-empty"):
                schema.apply_value(state, key, raw, "saved", environ=env)
        if eff_config_path is not None:
            config_loader.apply_mapping(state, config_loader.parse_config(eff_config_path, environ=env), "config", environ=env)
        if config_values:
            config_loader.apply_mapping(state, config_loader._validated(config_values, environ=env), "config", environ=env)
        config_loader.apply_mapping(state, schema.environment_values(env), "env", environ=env)
        _dl28_apply_cli_ops_to_state(state, eff_cli_ops, env, config_loader, require_external_secrets=require_external_secrets)
        if tui_values:
            config_loader.apply_mapping(state, tui_values, "tui", environ=env)
        if reset_smtp_port:
            schema.reset_value(state, "megaui.smtp_port")
        derived = schema.derive_values(state, environ=env, require_external_secrets=require_external_secrets)
    else:
        cli_ops_for_dir = list(eff_cli_ops)
        if "deployment.deploy_dir" in tui_values:
            cli_ops_for_dir.append(("cli_flag", ("deployment.deploy_dir", tui_values["deployment.deploy_dir"])))
        saved_path = config_loader.resolve_saved_state_path(
            environ=env,
            config_path=eff_config_path,
            config_values=config_values,
            cli_ops=cli_ops_for_dir,
        )
        effective_saved = saved_path if config_loader.saved_state_exists(saved_path, environ=env) else None
        prior_saved_observed = effective_saved is not None
        fallback_token = schema._DL28_SAVED_FALLBACK_CTX.set(saved_feishu or None)
        try:
            loader_saved_path = (
                effective_saved
                if effective_saved is not None
                else (schema._DL28_SAVED_FALLBACK_SENTINEL if saved_feishu else None)
            )
            derived = config_loader.load_state(
                saved_path=loader_saved_path,
                environ=env,
                config_path=eff_config_path,
                config_values=config_values,
                cli_ops=eff_cli_ops,
                tui_values=tui_values,
                require_external_secrets=require_external_secrets,
            )
        finally:
            schema._DL28_SAVED_FALLBACK_CTX.reset(fallback_token)
        if reset_smtp_port:
            schema.reset_value(derived, "megaui.smtp_port")
    if prior_saved_observed:
        derived["_dl08_prior_saved"] = True
    merged_trace_ops = dict(derived.get("_dl08_trace_ops") or {})
    for key in schema._DL08_TRACE_KEYS:
        if (
            merged_trace_ops.get(key) == "unset"
            and derived["provenance"].get(key) not in (None, "default", "saved", "generated")
        ):
            merged_trace_ops[key] = "set"
    trace_ops = {
        k: op
        for k, op in schema._dl08_fold_cli_ops(eff_cli_ops).items()
        if k in schema._DL08_TRACE_KEYS
    }
    merged_trace_ops.update(trace_ops)
    if merged_trace_ops:
        derived["_dl08_trace_ops"] = merged_trace_ops
    return derived


def _dl44_has_configured_scope(environ, *, config_path=None, config_values=None, cli_ops=()):
    """Return True if access.scope is configured via saved/config/env/cli before policy validation."""
    from deploy_local.py import config_loader

    env = os.environ if environ is None else environ
    eff_config_path = (
        config_path
        if config_path is not None
        else ((env.get("DL_CONFIG_FILE") or env.get("MEGA2_CONFIG") or "").strip() or None)
    )
    eff_cli_ops = list(cli_ops or ())
    raw_ops_json = (env.get("DL_SET_OPS_JSON") or "").strip()
    if raw_ops_json:
        try:
            extra_ops = json.loads(raw_ops_json)
        except ValueError as exc:
            raise ConfigError("INVALID_CONFIG", "Invalid DL_SET_OPS_JSON payload.") from exc
        if not isinstance(extra_ops, list):
            raise ConfigError("INVALID_CONFIG", "DL_SET_OPS_JSON must be a JSON list.")
        for item in extra_ops:
            if not isinstance(item, list) or len(item) != 2 or item[0] not in ("set", "unset"):
                raise ConfigError("INVALID_CONFIG", "Invalid entry in DL_SET_OPS_JSON.")
            eff_cli_ops.append((item[0], item[1]))
    cli_ops_for_dir = list(eff_cli_ops)
    deploy_dir = (env.get("DL_DEPLOY_DIR_CLI") or "").strip()
    if deploy_dir:
        cli_ops_for_dir.append(("cli_flag", ("deployment.deploy_dir", deploy_dir)))
    saved_path = config_loader.resolve_saved_state_path(
        environ=env,
        config_path=eff_config_path,
        config_values=config_values,
        cli_ops=cli_ops_for_dir,
    )
    probe = schema._blank_state()
    if config_loader.saved_state_exists(saved_path, environ=env):
        config_loader.apply_mapping(
            probe, schema.read_saved_values(saved_path, environ=env), "saved", environ=env
        )
    if eff_config_path is not None:
        config_loader.apply_mapping(
            probe, config_loader.parse_config(eff_config_path, environ=env), "config", environ=env
        )
    if config_values:
        config_loader.apply_mapping(
            probe, config_loader._validated(config_values, environ=env), "config", environ=env
        )
    config_loader.apply_mapping(probe, schema.environment_values(env), "env", environ=env)
    for op, item in eff_cli_ops:
        if op == "set":
            config_loader.apply_set(probe, item, environ=env)
        elif op == "unset":
            canonical = schema.DEPRECATED_KEY_ALIASES.get(item, item)
            schema.reset_value(probe, canonical)
        elif op == "cli_flag":
            schema.apply_value(
                probe, schema.DEPRECATED_KEY_ALIASES.get(item[0], item[0]), item[1], "cli", environ=env
            )
    return (probe.get("provenance") or {}).get("access.scope", "default") != "default"


def load_state_document(path, *, preserve_provenance=False):
    state = schema._blank_state()
    _load_port_state_document(state, str(path), preserve_provenance=preserve_provenance)
    return schema.derive_values(state, environ={}, require_external_secrets=False)


def emit_ports(model):
    """Render only the `ports: !override` fragments of a model."""
    lines = ["services:"]
    names = [name for name in SERVICE_ORDER if name in model["services"]]
    names.extend(name for name in model["services"] if name not in names)
    for name in names:
        ports = model["services"][name].get("ports_override")
        if ports is None:
            continue
        lines.append(f"  {name}:")
        lines.append("    ports: !override")
        for item in ports:
            lines.append(f"      - {_dq(item)}")
    lines.append("")
    return "\n".join(lines)


def _dq(value, escape_compose=True):
    text = str(value)
    schema._reject_control(None, text)
    schema._validate_utf8_string(None, text)
    if escape_compose:
        text = text.replace("$", "$$")
    return (
        json.dumps(text, ensure_ascii=False)
        .replace("\u0085", "\\u0085")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


_GENERATED_OVERRIDE_HEADER = "# Generated deploy-local override. Root compose files are not modified.\n"
_PORTS_OVERRIDE_MARKER = "# mega2-override-kind: ports\n"
_PORTS_OVERRIDE_HEADER = _GENERATED_OVERRIDE_HEADER + _PORTS_OVERRIDE_MARKER
_EMPTY_PORTS_OVERRIDE = _PORTS_OVERRIDE_HEADER + "services: {}\n"
_PORTS_OVERRIDE_ALLOWED_ENV_KEYS = frozenset({"PORT", "HOSTNAME", "MEGA_COLLAB_PORT", "MEGA_COLLAB_BIND"})
_PORTS_OVERRIDE_ALLOWED_SERVICES = frozenset({"postgres", "redis", "rustfs", "mega2", "megaui-collab", "megaui-next", "website-next", "nginx"})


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
        service_volumes = body.get("volumes") or []
        if service_volumes:
            lines.append("    volumes:")
            for item in service_volumes:
                lines.append(f"      - {_dq(render_bind_item(item))}")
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
                body = networks[name] or {}
                lines.append(f"  {name}:")
                if _is_external_resource(body):
                    lines.append("    external: true")
                    if body.get("name"):
                        lines.append(f"    name: {_dq(body['name'])}")
                else:
                    lines.append("    labels:")
                    for key in sorted(body.get("labels") or {}):
                        value = body["labels"][key]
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
        except ValueError:
            raise ConfigError("INVALID_CONFIG", "Service command could not be parsed.") from None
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


def _infer_base_platform_and_mode(config, *, active_only=False):
    raw_services = config["services"]
    if active_only:
        eff_services = {
            svc: cfg
            for svc, cfg in raw_services.items()
            if isinstance(cfg, dict) and _compose_service_effective_replicas(cfg, service_name=svc) > 0
        }
    else:
        eff_services = raw_services
    host_flags = {
        svc: (_compose_service_effective_network_mode(eff_services, svc) == "host")
        for svc in ("mega2", "megaui-next", "megaui-collab", "nginx")
        if svc in eff_services
    }
    if not host_flags and "website-next" in eff_services:
        host_flags["website-next"] = _compose_service_effective_network_mode(eff_services, "website-next") == "host"
    if len(set(host_flags.values())) > 1:
        raise ConfigError(
            "INVALID_CONFIG",
            "Base Compose document mixes host and bridge network modes across managed services.",
        )
    inferred_platform = ("linux" if next(iter(host_flags.values())) else "macos") if host_flags else None
    if "megaui-next" in eff_services or "website-next" in eff_services or "megaui-collab" in eff_services:
        inferred_mode = "megaui"
    elif "mega2" in eff_services:
        inferred_mode = "storage-only"
    else:
        inferred_mode = None
    return inferred_platform, inferred_mode


def _reconcile_base_platform_and_mode(state, config, *, run_derive=True, active_only=False):
    inferred_platform, inferred_mode = _infer_base_platform_and_mode(config, active_only=active_only)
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
        schema.derive_values(effective, environ={}, require_external_secrets=False)
    return effective


def _prepare_prior_state(prior_state, config, *, run_derive=True, active_only=False):
    if config is not None:
        inferred_platform, _ = _infer_base_platform_and_mode(config, active_only=active_only)
        vstates = prior_state.get("value_states") or {}
        if (
            inferred_platform is not None
            and vstates.get("deployment.platform") != "explicit"
            and prior_state["values"].get("deployment.platform") != inferred_platform
        ):
            prior_state = copy.deepcopy(prior_state)
            prior_state["values"]["deployment.platform"] = inferred_platform
            if run_derive:
                schema.derive_values(prior_state, environ={}, require_external_secrets=False)
    return prior_state


def _validate_base_compose_config(config, *, active_only=False):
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
        svc_replicas = _compose_service_effective_replicas(svc_body, service_name=svc_name) if active_only else 1
        if (
            svc_replicas > 0
            and svc_name in _BRIDGE_ONLY_MANAGED_SERVICES
            and _compose_service_effective_network_mode(config["services"], svc_name) == "host"
        ):
            raise ConfigError(
                "INVALID_CONFIG",
                f"Service {svc_name!r} requires bridge port publishing and cannot use network_mode='host'.",
            )
        if "ports" in svc_body and svc_body["ports"] is not None:
            _normalize_port_entries(svc_body["ports"], service=svc_name)
    _infer_base_platform_and_mode(config, active_only=active_only)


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
        eff_argv = _effective_mega2_argv(svc_cfg.get("command"), svc_cfg.get("entrypoint"))
        peeled = eff_argv[_peel_init_wrapper_prefix(eff_argv) :]
        http_port = _mega2_http_port_from_cmd(peeled, default="8000")
        raw_ssh = _cmd_flag(peeled, "--ssh-port")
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
    if svc_name in ("megaui-next", "website-next"):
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


def _resolve_web_override_service(raw_services):
    """Select the active Compose web service name (`megaui-next` or legacy `website-next`)."""
    candidates = ("megaui-next", "website-next")
    for cand in candidates:
        cfg = raw_services.get(cand)
        if not isinstance(cfg, dict) or _compose_service_effective_replicas(cfg, service_name=cand) == 0:
            continue
        if _compose_service_effective_network_mode(raw_services, cand) == "host":
            kind, _eff_env, _ovr = _resolve_megaui_host_invocation(
                cand,
                _env_as_dict(cfg.get("environment")),
                cfg.get("command"),
                cfg.get("entrypoint"),
                svc_cfg=cfg,
            )
            if kind in ("server", "server_next_cli"):
                return cand
        elif _normalize_port_entries(cfg.get("ports"), service=cand):
            return cand
    for cand in candidates:
        if cand in raw_services:
            return cand
    return "megaui-next"


def _validate_managed_bridge_sources(raw_sources, *, error_code="INVALID_SAVED_STATE"):
    """Validate serialized or in-memory `_managed_bridge_sources` endpoint records fail-closed."""
    if not isinstance(raw_sources, dict):
        raise ConfigError(error_code, "Managed bridge sources must be an object.")
    required_fields = {"service", "bind_ip", "host_port", "target", "protocol", "published", "entry_index"}
    validated = {}
    for raw_key, raw_entry in raw_sources.items():
        if not isinstance(raw_key, str) or raw_key not in schema.PORT_ROLE_KEYS:
            raise ConfigError(error_code, "Managed bridge sources contains an unknown port role key.", key=str(raw_key))
        if not isinstance(raw_entry, dict) or set(raw_entry) != required_fields:
            raise ConfigError(error_code, f"Managed bridge source for {raw_key} has invalid fields.", key=raw_key)
        svc = raw_entry["service"]
        if not isinstance(svc, str) or not svc or svc.strip() != svc:
            raise ConfigError(error_code, f"Managed bridge source for {raw_key} has an invalid service name.", key=raw_key)
        raw_ip = raw_entry["bind_ip"]
        if not isinstance(raw_ip, str) or not raw_ip:
            raise ConfigError(error_code, f"Managed bridge source for {raw_key} has an invalid bind_ip.", key=raw_key)
        norm_ip = _normalize_ipv4_host_ip(raw_ip)
        if norm_ip is None:
            raise ConfigError(error_code, f"Managed bridge source for {raw_key} has a non-IPv4 bind_ip.", key=raw_key)
        hp = raw_entry["host_port"]
        if not isinstance(hp, int) or isinstance(hp, bool) or not (1 <= hp <= 65535):
            raise ConfigError(error_code, f"Managed bridge source for {raw_key} has an invalid host_port.", key=raw_key)
        tgt = raw_entry["target"]
        if not isinstance(tgt, str) or not tgt.isdigit() or not (1 <= int(tgt) <= 65535) or str(int(tgt)) != tgt:
            raise ConfigError(error_code, f"Managed bridge source for {raw_key} has an invalid target port.", key=raw_key)
        if raw_entry["protocol"] != "tcp":
            raise ConfigError(error_code, f"Managed bridge source for {raw_key} has an unsupported protocol.", key=raw_key)
        pub = raw_entry["published"]
        if not isinstance(pub, str) or not pub:
            raise ConfigError(error_code, f"Managed bridge source for {raw_key} has an invalid published port.", key=raw_key)
        if "-" in pub:
            parts = pub.split("-")
            if (
                len(parts) != 2
                or not all(p.isdigit() and str(int(p)) == p for p in parts)
            ):
                raise ConfigError(error_code, f"Managed bridge source for {raw_key} has an invalid published range.", key=raw_key)
            p_lo, p_hi = int(parts[0]), int(parts[1])
            if not (1 <= p_lo <= hp <= p_hi <= 65535 and p_lo < p_hi):
                raise ConfigError(error_code, f"Managed bridge source for {raw_key} has an out-of-range published span.", key=raw_key)
        elif pub != str(hp):
            raise ConfigError(error_code, f"Managed bridge source for {raw_key} published port mismatches host_port.", key=raw_key)
        idx = raw_entry["entry_index"]
        if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0:
            raise ConfigError(error_code, f"Managed bridge source for {raw_key} has an invalid entry_index.", key=raw_key)
        validated[raw_key] = {
            "service": svc,
            "bind_ip": norm_ip,
            "host_port": hp,
            "target": tgt,
            "protocol": "tcp",
            "published": pub,
            "entry_index": idx,
        }
    return validated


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
    raw_managed_sources = state.get("_managed_bridge_sources")
    validated_managed_sources = {}
    if raw_managed_sources is not None:
        validated_managed_sources = _validate_managed_bridge_sources(raw_managed_sources, error_code="INVALID_CONFIG")
        for src_key, src in validated_managed_sources.items():
            src_svc = src["service"]
            if src_svc not in raw_services and not (src_svc == "nginx" and include_gateway):
                raise ConfigError(
                    "INVALID_CONFIG",
                    f"Managed bridge source for {src_key} references unknown service {src_svc!r}.",
                    key=src_key,
                )
            src_cfg = raw_services.get(src_svc) or {}
            if (src_cfg.get("network_mode") or "") == "host" or _compose_service_effective_network_mode(raw_services, src_svc) == "host":
                raise ConfigError(
                    "INVALID_CONFIG",
                    f"Managed bridge source for {src_key} references host-network service {src_svc!r}.",
                    key=src_key,
                )

    web_service = _resolve_web_override_service(raw_services)
    by_service = {}
    for binding in bindings:
        if binding["active"]:
            target_svc = web_service if binding["service"] == "megaui-next" else binding["service"]
            by_service.setdefault(target_svc, []).append(binding)

    managed_services = {spec["service"] for spec in schema.PORT_ROLES.values()} | {web_service}
    services_out = {}
    retained_publications = []
    service_iter = []
    for svc_name in SERVICE_ORDER:
        mapped = web_service if svc_name == "megaui-next" else svc_name
        if mapped not in service_iter:
            service_iter.append(mapped)
    for svc_name in service_iter:
        if svc_name not in managed_services:
            continue
        svc_bindings = by_service.get(svc_name) or []
        svc_cfg = raw_services.get(svc_name)
        if svc_cfg is None:
            if svc_name == "nginx" and include_gateway and svc_bindings:
                svc_cfg = {"network_mode": "host"} if platform == "linux" else {"ports": []}
            else:
                continue

        is_host_net = (
            (svc_cfg.get("network_mode") or "") == "host"
            or _compose_service_effective_network_mode(raw_services, svc_name) == "host"
        )
        if not is_host_net:
            role_targets = _bridge_service_target_ports(svc_name, svc_cfg, ssh_enabled)
            spec_service = "megaui-next" if svc_name == "website-next" else svc_name
            managed_targets = {
                (str(role_targets.get(spec["key"], spec["container_port"])), "tcp")
                for spec in schema.PORT_ROLES.values()
                if spec["service"] == spec_service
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
                for host_ip, pub_str, tgt, proto, rendered_item in current_entries:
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
            else:
                managed_sources = validated_managed_sources
                prior_by_key = (
                    {b["key"]: b for b in prior_bindings if b["active"]}
                    if prior_state is not None
                    else {}
                )
                active_by_target = {}
                for b in svc_bindings:
                    b_tgt = str(role_targets.get(b["key"], b["container_port"]))
                    active_by_target.setdefault((b_tgt, "tcp"), []).append(b)
                inactive_managed_targets = managed_targets - set(active_by_target)

                def _entry_norm_ip(raw_ip):
                    if not raw_ip:
                        return "0.0.0.0"
                    norm = _normalize_ipv4_host_ip(raw_ip)
                    return norm if norm is not None else raw_ip

                replacement_by_index = {}
                replacement_for_binding_id = {}
                assigned_indices = set()
                for (tgt_key, proto_key), target_bindings in active_by_target.items():
                    matching_indices = [
                        idx for idx, (_, _, e_tgt, e_proto, _) in enumerate(current_entries)
                        if (e_tgt, e_proto) == (tgt_key, proto_key)
                    ]
                    if not matching_indices:
                        for b in target_bindings:
                            if managed_sources.get(b["key"]) is not None:
                                raise ConfigError(
                                    "INVALID_CONFIG",
                                    f"Managed bridge source for {b['key']} references missing target {tgt_key}/{proto_key} on service {svc_name!r}.",
                                    key=b["key"],
                                )
                        continue
                    fixed_indices = [idx for idx in matching_indices if current_entries[idx][1]]
                    for b in target_bindings:
                        b_key = b["key"]
                        src = managed_sources.get(b_key)
                        matched_idx = None
                        if src is not None:
                            if (src["service"], str(src["target"]), str(src["protocol"])) != (svc_name, tgt_key, proto_key):
                                raise ConfigError(
                                    "INVALID_CONFIG",
                                    f"Managed bridge source for {b_key} contradicts service {svc_name!r} target {tgt_key}/{proto_key}.",
                                    key=b_key,
                                )
                            prior_b = prior_by_key.get(b_key)
                            if prior_b is not None and (str(prior_b["bind_ip"]), str(prior_b["host_port"])) != (str(src["bind_ip"]), str(src["host_port"])):
                                raise ConfigError(
                                    "INVALID_CONFIG",
                                    f"Managed bridge source for {b_key} conflicts with --prior-state-json.",
                                    key=b_key,
                                )
                            src_pub = str(src.get("published") or "")
                            if "-" in src_pub:
                                raise ConfigError(
                                    "INVALID_CONFIG",
                                    f"Cannot partially rewrite range publication {src_pub!r} for {b_key} on service {svc_name!r}.",
                                    key=b_key,
                                )
                            cands = [
                                idx for idx in matching_indices
                                if idx not in assigned_indices
                                and _entry_norm_ip(current_entries[idx][0]) == str(src.get("bind_ip") or "")
                                and current_entries[idx][1] == str(src.get("host_port") or "")
                            ]
                            if len(cands) == 1:
                                matched_idx = cands[0]
                            elif len(cands) > 1 and src.get("entry_index") in cands:
                                matched_idx = int(src["entry_index"])
                            elif not cands:
                                idem_cands = [
                                    idx for idx in matching_indices
                                    if idx not in assigned_indices
                                    and _entry_norm_ip(current_entries[idx][0]) == str(b["bind_ip"])
                                    and current_entries[idx][1] == str(b["host_port"])
                                ]
                                if len(idem_cands) == 1:
                                    matched_idx = idem_cands[0]
                            if matched_idx is None:
                                raise ConfigError(
                                    "INVALID_CONFIG",
                                    f"Cannot uniquely identify original publication for {b_key} on service {svc_name!r} target {tgt_key}/{proto_key}.",
                                    key=b_key,
                                )
                        elif len(matching_indices) == 1 and len(target_bindings) == 1 and matching_indices[0] not in assigned_indices:
                            matched_idx = matching_indices[0]
                        elif len(fixed_indices) == 1 and len(target_bindings) == 1 and fixed_indices[0] not in assigned_indices:
                            matched_idx = fixed_indices[0]
                        else:
                            avail_cands = [idx for idx in matching_indices if idx not in assigned_indices]
                            prior_b = prior_by_key.get(b_key)
                            if prior_b is not None:
                                prior_cands = [
                                    idx for idx in avail_cands
                                    if _entry_norm_ip(current_entries[idx][0]) == str(prior_b["bind_ip"])
                                    and current_entries[idx][1] == str(prior_b["host_port"])
                                ]
                                if len(prior_cands) == 1:
                                    matched_idx = prior_cands[0]
                            if matched_idx is None:
                                idem_cands = [
                                    idx for idx in avail_cands
                                    if _entry_norm_ip(current_entries[idx][0]) == str(b["bind_ip"])
                                    and current_entries[idx][1] == str(b["host_port"])
                                ]
                                if len(idem_cands) == 1:
                                    matched_idx = idem_cands[0]
                            if matched_idx is None:
                                raise ConfigError(
                                    "INVALID_CONFIG",
                                    f"Ambiguous bridge port publications for {b_key} on service {svc_name!r} target {tgt_key}/{proto_key}; original endpoint identity cannot be established.",
                                    key=b_key,
                                )
                        assigned_indices.add(matched_idx)
                        replacement_by_index[matched_idx] = (b, tgt_key)
                        replacement_for_binding_id[b_key] = (matched_idx, tgt_key)

                desired_specs = []
                for b in svc_bindings:
                    b_tgt = str(role_targets.get(b["key"], b["container_port"]))
                    matched_info = replacement_for_binding_id.get(b["key"])
                    if matched_info is not None:
                        m_idx, m_tgt = matched_info
                        rendered_item = current_entries[m_idx][4]
                        if (
                            isinstance(rendered_item, dict)
                            and (
                                rendered_item.get("name")
                                or rendered_item.get("app_protocol")
                                or str(rendered_item.get("mode") or "ingress") != "ingress"
                            )
                        ):
                            rep_entry = dict(rendered_item)
                            rep_entry["target"] = int(m_tgt)
                            rep_entry["protocol"] = "tcp"
                            rep_entry["published"] = str(b["host_port"])
                            rep_entry["host_ip"] = b["bind_ip"]
                            desired_specs.append(rep_entry)
                            continue
                        b_tgt = m_tgt
                    desired_specs.append(f"{b['bind_ip']}:{b['host_port']}:{b_tgt}")
                for idx, (host_ip, pub_str, tgt, proto, rendered_item) in enumerate(current_entries):
                    if idx in replacement_by_index:
                        continue
                    if (tgt, proto) in inactive_managed_targets:
                        continue
                    desired_specs.append(rendered_item)
                    retained_publications.append((svc_name, host_ip, pub_str, tgt, proto))
            if desired_specs != current_specs:
                services_out.setdefault(svc_name, {})["ports_override"] = desired_specs

            if svc_name == "mega2":
                ep_argv = _command_argv(svc_cfg.get("entrypoint")) if svc_cfg.get("entrypoint") is not None else []
                base_cmd = _command_argv(svc_cfg.get("command"))
                eff_argv = ep_argv + base_cmd
                peeled_eff = eff_argv[_peel_init_wrapper_prefix(eff_argv) :]
                base_host = _cmd_flag(peeled_eff, "--host") or "0.0.0.0"
                base_http_port = role_targets["ports.mega2_http"]
                base_ssh_port = role_targets["ports.mega2_ssh"]
                cur_bindings, cur_complete = _parse_mega2_service_cmd_with_meta(eff_argv, strict=False)
                cur_keys = {rk for rk, _, _, _ in cur_bindings}
                if ssh_enabled:
                    already_matches = (
                        bool(ep_argv)
                        and cur_complete
                        and cur_keys == {"ports.mega2_http", "ports.mega2_ssh"}
                        and any(rk == "ports.mega2_http" and str(p) == base_http_port for rk, _, _, p in cur_bindings)
                        and any(rk == "ports.mega2_ssh" and str(p) == base_ssh_port for rk, _, _, p in cur_bindings)
                    )
                    if not already_matches:
                        desired_cmd = _rewrite_mega2_command_for_entrypoint(
                            ep_argv,
                            base_cmd,
                            [
                                "service", "multi", "http", "ssh",
                                "--host", base_host,
                                "-p", base_http_port,
                                "--ssh-port", base_ssh_port,
                            ],
                        )
                        if desired_cmd != base_cmd:
                            services_out.setdefault(svc_name, {})["command"] = desired_cmd
                elif "ports.mega2_ssh" in cur_keys or _cmd_flag(peeled_eff, "--ssh-port") is not None or ("ssh" in peeled_eff and not cur_complete):
                    desired_cmd = _rewrite_mega2_command_for_entrypoint(
                        ep_argv,
                        base_cmd,
                        ["service", "http", "--host", base_host, "-p", base_http_port],
                    )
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
            ep_argv = _command_argv(svc_cfg.get("entrypoint")) if svc_cfg.get("entrypoint") is not None else []
            base_cmd = _command_argv(svc_cfg.get("command"))
            eff_argv = ep_argv + base_cmd
            peeled_eff = eff_argv[_peel_init_wrapper_prefix(eff_argv) :]
            old_http = _mega2_http_port_from_cmd(peeled_eff, default="8000")
            if ssh_enabled and ssh_binding is not None:
                desired_service_args = [
                    "service", "multi", "http", "ssh",
                    "--host", "127.0.0.1",
                    "-p", new_http,
                    "--ssh-port", str(ssh_binding["host_port"]),
                ]
                expected_host_bindings = [
                    ("ports.mega2_http", "mega2_http", "127.0.0.1", int(new_http)),
                    ("ports.mega2_ssh", "mega2_ssh", "127.0.0.1", int(ssh_binding["host_port"])),
                ]
            else:
                desired_service_args = ["service", "http", "--host", "127.0.0.1", "-p", new_http]
                expected_host_bindings = [("ports.mega2_http", "mega2_http", "127.0.0.1", int(new_http))]
            cur_bindings, cur_complete = _parse_mega2_service_cmd_with_meta(eff_argv, strict=False)
            if not (ep_argv and cur_complete and cur_bindings == expected_host_bindings):
                desired_cmd = _rewrite_mega2_command_for_entrypoint(ep_argv, base_cmd, desired_service_args)
                if desired_cmd != base_cmd:
                    services_out.setdefault(svc_name, {})["command"] = desired_cmd
            hc_test = _updated_healthcheck_test(svc_cfg, old_http, new_http)
            if hc_test is not None:
                services_out.setdefault(svc_name, {})["healthcheck_test"] = hc_test
        elif svc_name in ("megaui-next", "website-next", "megaui-collab"):
            role_key, port_env, default_port, bind_env = (
                ("ports.web", "PORT", "7001", "HOSTNAME")
                if svc_name in ("megaui-next", "website-next")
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
        if not isinstance(svc_cfg, dict) or _compose_service_effective_network_mode(raw_services, svc_name) == "host":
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


_MAX_NGINX_CONF_BYTES = 262144
_MAX_NGINX_INCLUDE_FILES = 32
_MAX_NGINX_INCLUDE_DEPTH = 8
_NGINX_NON_LISTENER_BUILTINS = frozenset(
    {
        "/etc/nginx/mime.types",
        "/etc/nginx/fastcgi_params",
        "/etc/nginx/uwsgi_params",
        "/etc/nginx/scgi_params",
        "/etc/nginx/proxy_params",
        "/etc/nginx/fastcgi.conf",
    }
)


def _validate_probe_ipv4(bind_ip, *, key="access.bind_ip"):
    if not isinstance(bind_ip, str) or not bind_ip or bind_ip != bind_ip.strip():
        raise ConfigError("INVALID_VALUE", "Expected a valid IPv4 bind address.", key=key)
    schema._reject_control(key, bind_ip)
    schema._validate_utf8_string(key, bind_ip)
    try:
        return str(ipaddress.IPv4Address(bind_ip))
    except ValueError:
        raise ConfigError("INVALID_VALUE", "Expected a valid IPv4 bind address.", key=key) from None


def _validate_probe_port(port, *, min_port=1024, max_port=65535, key=None):
    if isinstance(port, bool) or not isinstance(port, int) or port < min_port or port > max_port:
        raise ConfigError(
            "INVALID_VALUE",
            f"Expected a TCP port integer in {min_port}..{max_port}.",
            key=key,
        )
    return int(port)


def _find_system_tool(name, fallbacks):
    found = shutil.which(name)
    if found:
        return found
    for cand in fallbacks:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _parse_proc_stat_ppid(pid_int):
    stat_path = f"/proc/{pid_int}/stat"
    try:
        with open(stat_path, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
    except OSError:
        return None
    _, sep, after = txt.rpartition(")")
    if not sep:
        return None
    parts = after.split()
    if len(parts) < 2:
        return None
    raw_ppid = parts[1]
    return int(raw_ppid) if raw_ppid.isdecimal() else None


def _read_parent_pid(pid):
    pid_int = int(pid)
    if sys.platform.startswith("linux") and os.path.isdir("/proc"):
        proc_ppid = _parse_proc_stat_ppid(pid_int)
        if proc_ppid is not None:
            return proc_ppid
    ps_bin = _find_system_tool("ps", ("/bin/ps", "/usr/bin/ps"))
    if not ps_bin:
        return None
    try:
        proc = subprocess.run(
            [ps_bin, "-o", "ppid=", "-p", str(pid_int)],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    txt = (proc.stdout or "").strip()
    return int(txt) if txt.isdecimal() else None


def _pid_belongs_to_root(listener_pid, root_pid):
    if isinstance(listener_pid, bool) or isinstance(root_pid, bool):
        return False
    if listener_pid <= 0 or root_pid <= 0:
        return False
    cur = int(listener_pid)
    target = int(root_pid)
    for _ in range(30):
        if cur == target:
            return True
        if cur <= 1:
            return False
        ppid = _read_parent_pid(cur)
        if ppid is None or ppid <= 0 or ppid == cur:
            return False
        cur = ppid
    return False


def _parse_proc_net_tcp_lines(lines, port_int, *, is_v6=False):
    """Parse iterable /proc/net/tcp{,6} lines for LISTEN sockets on `port_int` -> list of `(ip, uid, inode)`."""
    matches = []
    for idx, line in enumerate(lines):
        if idx == 0 and line.lstrip().startswith("sl"):
            continue
        parts = line.split()
        if len(parts) < 10 or parts[3].upper() != "0A":
            continue
        hex_ip, sep, hex_port = parts[1].partition(":")
        if not sep:
            continue
        try:
            sock_port = int(hex_port, 16)
        except ValueError:
            continue
        if sock_port != port_int:
            continue
        try:
            if not is_v6 and len(hex_ip) == 8:
                norm_ip = socket.inet_ntoa(struct.pack("=I", int(hex_ip, 16)))
            elif is_v6 and len(hex_ip) == 32:
                raw_bytes = b"".join(struct.pack("=I", int(hex_ip[idx_w:idx_w + 8], 16)) for idx_w in (0, 8, 16, 24))
                v6_addr = ipaddress.IPv6Address(raw_bytes)
                if v6_addr.is_unspecified:
                    norm_ip = "0.0.0.0"
                elif v6_addr.ipv4_mapped is not None:
                    norm_ip = str(v6_addr.ipv4_mapped)
                else:
                    continue
            else:
                continue
            uid = int(parts[7])
        except (ValueError, OSError):
            continue
        inode = parts[9] if parts[9].isdecimal() and parts[9] != "0" else ""
        matches.append((norm_ip, uid, inode))
    return matches


def _proc_net_tcp_listeners(port_int):
    """Parse Linux /proc/net/tcp{,6} LISTEN sockets on `port_int` with UID and readable PID resolution."""
    if not os.path.isfile("/proc/net/tcp"):
        return None
    matches = []
    for path, is_v6 in (("/proc/net/tcp", False), ("/proc/net/tcp6", True)):
        if is_v6 and not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.read().splitlines()
        except OSError:
            if not is_v6:
                return None
            continue
        matches.extend(_parse_proc_net_tcp_lines(lines, port_int, is_v6=is_v6))

    inode_pids = {}
    wanted_inodes = {inode for _, _, inode in matches if inode}
    if wanted_inodes and os.path.isdir("/proc"):
        try:
            proc_entries = os.listdir("/proc")
        except OSError:
            proc_entries = []
        for entry in proc_entries:
            if not entry.isdecimal():
                continue
            fd_dir = f"/proc/{entry}/fd"
            try:
                fds = os.listdir(fd_dir)
            except OSError:
                continue
            pid_int = int(entry)
            for fd_name in fds:
                try:
                    target = os.readlink(f"{fd_dir}/{fd_name}")
                except OSError:
                    continue
                if target.startswith("socket:[") and target.endswith("]"):
                    ino = target[8:-1]
                    if ino in wanted_inodes:
                        inode_pids.setdefault(ino, []).append(pid_int)

    rows = []
    for norm_ip, uid, inode in matches:
        pids = sorted(set(inode_pids.get(inode, []))) if inode else []
        if pids:
            for p in pids:
                rows.append({"pid": p, "uid": uid, "inode": inode or None, "bind_ip": norm_ip})
        else:
            rows.append({"pid": 0, "uid": uid, "inode": inode or None, "bind_ip": norm_ip})
    return rows


def _container_subtree_uids(container_pid):
    """Collect UIDs visible in `container_pid` and its descendant processes."""
    if isinstance(container_pid, bool) or not isinstance(container_pid, int) or container_pid <= 0:
        return set()
    root_int = int(container_pid)
    children = {}
    uids = set()
    proc_status = f"/proc/{root_int}/status"
    if sys.platform.startswith("linux") and os.path.isfile(proc_status):
        try:
            entries = os.listdir("/proc")
        except OSError:
            entries = []
        for entry in entries:
            if not entry.isdecimal():
                continue
            pid_int = int(entry)
            ppid = _parse_proc_stat_ppid(pid_int)
            if ppid is not None:
                children.setdefault(ppid, []).append(pid_int)
        queue = [root_int]
        visited = set()
        while queue and len(visited) < 512:
            cur = queue.pop(0)
            if cur in visited:
                continue
            visited.add(cur)
            try:
                with open(f"/proc/{cur}/status", "r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if line.startswith("Uid:"):
                            for tok in line.split()[1:]:
                                if tok.isdecimal():
                                    uids.add(int(tok))
                            break
            except OSError:
                pass
            for ch in children.get(cur, ()):
                if ch not in visited:
                    queue.append(ch)
        return uids

    ps_bin = _find_system_tool("ps", ("/bin/ps", "/usr/bin/ps"))
    if not ps_bin:
        return set()
    try:
        proc = subprocess.Popen(
            [ps_bin, "-eo", "pid=,ppid=,uid="],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        probe_pid = proc.pid
        stdout, _ = proc.communicate(timeout=5)
    except (OSError, subprocess.SubprocessError):
        return set()
    if proc.returncode != 0:
        return set()
    pid_uids = {}
    for line in (stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        if parts[0].isdecimal() and parts[1].isdecimal() and parts[2].isdecimal():
            p_int = int(parts[0])
            if p_int == probe_pid:
                continue
            pp_int = int(parts[1])
            pid_uids[p_int] = int(parts[2])
            children.setdefault(pp_int, []).append(p_int)
    queue = [root_int]
    visited = set()
    while queue and len(visited) < 512:
        cur = queue.pop(0)
        if cur in visited:
            continue
        visited.add(cur)
        if cur in pid_uids:
            uids.add(pid_uids[cur])
        for ch in children.get(cur, ()):
            if ch not in visited:
                queue.append(ch)
    return uids


def _merge_listener_records(lsof_rows, secondary_rows):
    """Merge partial `lsof` visibility with `ss`/`/proc/net/tcp` records without dropping distinct sockets."""
    merged = [dict(r) for r in lsof_rows]
    by_ip_pid = {}
    matched_inodes_by_ip = {}
    for idx, row in enumerate(merged):
        if row["pid"] > 0:
            by_ip_pid[(row["bind_ip"], row["pid"])] = idx
            if row.get("inode"):
                matched_inodes_by_ip.setdefault(row["bind_ip"], set()).add(row["inode"])

    hidden_rows = []
    for row in secondary_rows:
        r = dict(row)
        if r["pid"] > 0:
            match_idx = by_ip_pid.get((r["bind_ip"], r["pid"]))
            if match_idx is not None:
                existing = merged[match_idx]
                if existing.get("uid") is None and r.get("uid") is not None:
                    existing["uid"] = r["uid"]
                if not existing.get("inode") and r.get("inode"):
                    existing["inode"] = r["inode"]
                elif existing.get("inode") and r.get("inode") and r["inode"] != existing["inode"]:
                    merged.append(r)
            else:
                by_ip_pid[(r["bind_ip"], r["pid"])] = len(merged)
                merged.append(r)
            if r.get("inode"):
                matched_inodes_by_ip.setdefault(r["bind_ip"], set()).add(r["inode"])
        else:
            hidden_rows.append(r)

    seen_hidden = set()
    for r in hidden_rows:
        ino = r.get("inode")
        if ino and ino in matched_inodes_by_ip.get(r["bind_ip"], ()):
            continue
        sig = (r["bind_ip"], r.get("uid"), ino)
        if sig in seen_hidden:
            continue
        seen_hidden.add(sig)
        merged.append(r)
    return merged


def _host_tcp_listener_records_with_meta(port):
    """Return `(records, linux_priv_indep_ok)` across `lsof`, `ss`, and `/proc/net/tcp`, or `(None, False)`."""
    port_int = int(port)
    any_ok = False
    lsof_rows = []
    lsof_bin = _find_system_tool("lsof", ("/usr/sbin/lsof", "/usr/bin/lsof"))
    if lsof_bin:
        try:
            proc = subprocess.run(
                [lsof_bin, "-nP", f"-iTCP:{port_int}", "-sTCP:LISTEN", "-Fpn"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode in (0, 1):
                any_ok = True
                cur_pid = 0
                for line in (proc.stdout or "").splitlines():
                    if not line:
                        continue
                    tag, val = line[0], line[1:]
                    if tag == "p":
                        cur_pid = int(val) if val.isdecimal() else 0
                    elif tag == "n":
                        host_part, sep, port_part = val.rpartition(":")
                        if not sep or port_part != str(port_int):
                            continue
                        norm_ip = _normalize_listener_host_ip(host_part)
                        if norm_ip is None:
                            continue
                        lsof_rows.append({"pid": cur_pid, "uid": None, "inode": None, "bind_ip": norm_ip})
        except (OSError, subprocess.SubprocessError):
            pass

    ss_rows = []
    ss_ok = False
    ss_bin = _find_system_tool("ss", ("/usr/bin/ss", "/usr/sbin/ss", "/sbin/ss", "/bin/ss"))
    if ss_bin:
        ss_proc = None
        for ss_flags in (("-H", "-ltnpe"), ("-H", "-ltnp")):
            try:
                cand = subprocess.run(
                    [ss_bin, *ss_flags, f"sport = :{port_int}"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if cand.returncode == 0:
                    ss_proc = cand
                    break
            except (OSError, subprocess.SubprocessError):
                continue
        if ss_proc is not None:
            ss_ok = True
            any_ok = True
            for line in (ss_proc.stdout or "").splitlines():
                fields = line.split()
                if len(fields) < 4:
                    continue
                local_addr = fields[3]
                host_part, sep, port_part = local_addr.rpartition(":")
                if not sep or port_part != str(port_int):
                    continue
                norm_ip = _normalize_listener_host_ip(host_part)
                if norm_ip is None:
                    continue
                pids = [int(m) for m in re.findall(r"pid=([0-9]+)", line) if m.isdecimal()]
                if not pids:
                    pids = [0]
                ino_m = re.search(r"\bino:([0-9]+)\b", line)
                cur_inode = ino_m.group(1) if (ino_m and ino_m.group(1) != "0") else None
                uid_m = re.search(r"\buid:([0-9]+)\b", line)
                if uid_m:
                    cur_uid = int(uid_m.group(1))
                elif cur_inode is not None:
                    # iproute2 `ss -e` omits `uid:0` on root-owned sockets.
                    cur_uid = 0
                else:
                    cur_uid = None
                for cur_pid in pids:
                    ss_rows.append({"pid": cur_pid, "uid": cur_uid, "inode": cur_inode, "bind_ip": norm_ip})

    proc_ok = False
    proc_rows = []
    if not ss_rows and sys.platform.startswith("linux") and os.path.isfile("/proc/net/tcp"):
        cand_proc = _proc_net_tcp_listeners(port_int)
        if cand_proc is not None:
            any_ok = True
            proc_ok = True
            proc_rows = cand_proc

    if not any_ok:
        return None, False
    secondary = ss_rows if (ss_ok and ss_rows) else proc_rows
    return _merge_listener_records(lsof_rows, secondary), bool(ss_ok or proc_ok)


def _host_tcp_listener_records(port):
    """Return merged list of {pid, uid, inode, bind_ip} dicts across `lsof`, `ss`, and `/proc/net/tcp`, or None."""
    return _host_tcp_listener_records_with_meta(port)[0]


def _host_tcp_listeners_for_port(port):
    """Return list of (pid, norm_ip) for live TCP LISTEN sockets on `port`, or None on lookup failure."""
    records = _host_tcp_listener_records(port)
    if records is None:
        return None
    return [(r["pid"], r["bind_ip"]) for r in records]


def _bsd_netstat_tcp_listeners(port_int):
    """Enumerate TCP LISTEN endpoints on BSD/macOS via privilege-independent `netstat -an -p tcp`, or None."""
    netstat_bin = _find_system_tool("netstat", ("/usr/sbin/netstat", "/usr/bin/netstat", "/sbin/netstat", "/bin/netstat"))
    if not netstat_bin:
        return None
    try:
        proc = subprocess.run(
            [netstat_bin, "-an", "-p", "tcp"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    target_port = str(int(port_int))
    rows = []
    seen_ips = set()
    for line in (proc.stdout or "").splitlines():
        fields = line.split()
        if len(fields) < 6 or fields[-1] != "LISTEN":
            continue
        if fields[0].lower() not in ("tcp4", "tcp46", "tcp"):
            continue
        host_part, sep, port_part = fields[3].rpartition(".")
        if not sep or port_part != target_port:
            continue
        norm_ip = _normalize_listener_host_ip(host_part)
        if norm_ip is None or norm_ip in seen_ips:
            continue
        seen_ips.add(norm_ip)
        rows.append({"pid": 0, "uid": None, "inode": None, "bind_ip": norm_ip})
    return rows


_CONTAINER_INODE_CHECK_SH = (
    'ino="$1"\n'
    'pdir="${2:-/proc}"\n'
    'unreadable=0\n'
    'saw_fd=0\n'
    'if command -v readlink >/dev/null 2>&1; then\n'
    '  for pd in "$pdir"/[0-9]*; do\n'
    '    [ -d "$pd" ] || continue\n'
    '    fdd="$pd/fd"\n'
    '    if [ ! -r "$fdd" ] || [ ! -x "$fdd" ]; then\n'
    '      [ -e "$pd" ] && unreadable=1\n'
    '      continue\n'
    '    fi\n'
    '    for f in "$fdd"/*; do\n'
    '      [ -L "$f" ] || [ -e "$f" ] || continue\n'
    '      saw_fd=1\n'
    '      if t=$(readlink "$f" 2>/dev/null); then\n'
    '        if [ "$t" = "socket:[$ino]" ]; then\n'
    '          printf \'DL83_INODE_MATCH\\n\'\n'
    '          exit 0\n'
    '        fi\n'
    '      elif [ -L "$f" ] || [ -e "$f" ]; then\n'
    '        unreadable=1\n'
    '      fi\n'
    '    done\n'
    '  done\n'
    '  if [ "$unreadable" -eq 1 ] || [ "$saw_fd" -eq 0 ]; then\n'
    '    printf \'DL83_INODE_UNREADABLE\\n\'\n'
    '    exit 2\n'
    '  fi\n'
    '  printf \'DL83_INODE_ABSENT\\n\'\n'
    '  exit 1\n'
    'fi\n'
    'for pd in "$pdir"/[0-9]*; do\n'
    '  [ -d "$pd" ] || continue\n'
    '  fdd="$pd/fd"\n'
    '  if [ ! -r "$fdd" ] || [ ! -x "$fdd" ]; then\n'
    '    [ -e "$pd" ] && unreadable=1\n'
    '    continue\n'
    '  fi\n'
    '  has_entries=0\n'
    '  for _f in "$fdd"/*; do\n'
    '    [ -L "$_f" ] || [ -e "$_f" ] || continue\n'
    '    has_entries=1\n'
    '    break\n'
    '  done\n'
    '  if out=$(ls -l "$fdd" 2>/dev/null); then\n'
    '    case "$out" in\n'
    '      *"socket:[$ino]"*)\n'
    '        printf \'DL83_INODE_MATCH\\n\'\n'
    '        exit 0\n'
    '        ;;\n'
    '    esac\n'
    '    case "$out" in\n'
    '      *"->"*) saw_fd=1 ;;\n'
    '      *) [ "$has_entries" -eq 1 ] && unreadable=1 ;;\n'
    '    esac\n'
    '  else\n'
    '    [ -e "$pd" ] && unreadable=1\n'
    '  fi\n'
    'done\n'
    'if [ "$unreadable" -eq 1 ] || [ "$saw_fd" -eq 0 ]; then\n'
    '  printf \'DL83_INODE_UNREADABLE\\n\'\n'
    '  exit 2\n'
    'fi\n'
    'printf \'DL83_INODE_ABSENT\\n\'\n'
    'exit 1\n'
)


def _verify_container_socket_inode(docker_bin, container_id, inode):
    """Verify inside `container_id` PID namespace whether `socket:[inode]` is held -> verified/foreign/unverified."""
    if not isinstance(container_id, str) or not container_id or any(ch.isspace() or ord(ch) < 32 for ch in container_id):
        return "unverified"
    if not isinstance(inode, str) or not inode.isdecimal() or inode == "0":
        return "unverified"
    resolved_docker = docker_bin if os.path.isabs(docker_bin) else shutil.which(docker_bin)
    if not resolved_docker:
        return "unverified"
    for extra in ((), ("--privileged", "-u", "0"), ("-u", "0")):
        try:
            proc = subprocess.run(
                [resolved_docker, "exec", *extra, container_id, "sh", "-c", _CONTAINER_INODE_CHECK_SH, "_", inode],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return "unverified"
        out = proc.stdout or ""
        if proc.returncode == 0 and "DL83_INODE_MATCH" in out:
            return "verified"
        if proc.returncode == 1 and "DL83_INODE_ABSENT" in out:
            return "foreign"
    return "unverified"


def _verify_host_net_listener_owner(bind_ip, port, container_pid, *, container_id=None, docker_bin="docker"):
    """Fail-closed verification of live TCP LISTEN ownership -> ('verified'|'foreign'|'unverified', reason)."""
    if isinstance(container_pid, bool) or not isinstance(container_pid, int) or container_pid <= 0:
        return "foreign", f"container has no active host PID on {bind_ip}:{port}"
    rows = _host_tcp_listener_records(port)
    if rows is None:
        return "unverified", f"host TCP listener inspection is unavailable for {bind_ip}:{port}"
    overlapping = [r for r in rows if _host_ips_overlap(bind_ip, r["bind_ip"])]
    if not overlapping:
        return "unverified", f"no live TCP LISTEN socket matched {bind_ip}:{port}"
    for r in overlapping:
        if r["pid"] > 0 and not _pid_belongs_to_root(r["pid"], container_pid):
            return "foreign", f"listener PID {r['pid']} is outside container PID {container_pid}"
    hidden_pid_rows = [r for r in overlapping if r["pid"] <= 0]
    if hidden_pid_rows:
        subtree_uids = _container_subtree_uids(container_pid)
        if not subtree_uids:
            return "unverified", f"cannot inspect UID subtree for container PID {container_pid}"
        for r in hidden_pid_rows:
            if r["uid"] is None:
                return "unverified", f"listener UID unavailable for {bind_ip}:{port}"
            if r["uid"] not in subtree_uids:
                return "foreign", f"listener UID {r['uid']} is outside container PID {container_pid} subtree"
            if not r.get("inode") or not container_id:
                return "unverified", f"socket inode or container id unavailable to prove ownership of {bind_ip}:{port}"
            inode_status = _verify_container_socket_inode(docker_bin, container_id, r["inode"])
            if inode_status == "foreign":
                return "foreign", f"socket inode {r['inode']} is not held by container {container_id}"
            if inode_status != "verified":
                return "unverified", f"container inode verification failed for {container_id} on {bind_ip}:{port}"
    return "verified", None


def _probe_socket_bind(bind_ip, port_int, *, reuse_addr=False):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if reuse_addr:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((bind_ip, port_int))
        return None
    except OSError as exc:
        return exc
    finally:
        sock.close()


def _probe_error_result(norm_ip, port_int, exc):
    err_num = exc.errno
    err_name = errno.errorcode.get(err_num, f"ERRNO_{err_num}")
    if err_num == errno.EADDRINUSE:
        reason = "in_use"
    elif err_num == errno.EADDRNOTAVAIL:
        reason = "addr_not_avail"
    elif err_num in (errno.EACCES, errno.EPERM):
        reason = "permission_denied"
    else:
        reason = "probe_error"
    return {
        "available": False,
        "bind_ip": norm_ip,
        "port": port_int,
        "errno": err_name,
        "reason": reason,
        "detail": str(exc),
    }


def _unprivileged_port_start():
    if sys.platform.startswith("linux"):
        try:
            raw = Path("/proc/sys/net/ipv4/ip_unprivileged_port_start").read_text(encoding="utf-8").strip()
            val = int(raw)
            if 0 <= val <= 65535:
                return val
        except (OSError, ValueError):
            pass
    return 1024


def _is_unprivileged_low_port_eacces(port_int, probe):
    return (
        isinstance(probe, dict)
        and probe.get("reason") == "permission_denied"
        and probe.get("errno") == "EACCES"
        and os.geteuid() != 0
        and 1 <= int(port_int) < min(1024, _unprivileged_port_start())
    )


def probe_tcp_bind(bind_ip, port, *, min_port=1, key=None):
    """Probe (bind_ip, port) availability without treating kernel TIME_WAIT entries as occupied."""
    norm_ip = _validate_probe_ipv4(bind_ip)
    port_int = _validate_probe_port(port, min_port=min_port, key=key)
    if sys.platform.startswith("linux"):
        exc = _probe_socket_bind(norm_ip, port_int, reuse_addr=True)
        if exc is not None:
            return _probe_error_result(norm_ip, port_int, exc)
    else:
        exc = _probe_socket_bind(norm_ip, port_int, reuse_addr=False)
        if exc is not None:
            if exc.errno != errno.EADDRINUSE:
                return _probe_error_result(norm_ip, port_int, exc)
            # Disambiguate TIME_WAIT-only state from live LISTEN sockets on BSD/macOS.
            re_exact = _probe_socket_bind(norm_ip, port_int, reuse_addr=True)
            if re_exact is not None:
                return _probe_error_result(norm_ip, port_int, re_exact if re_exact.errno == errno.EADDRINUSE else exc)
            peer_ip = "0.0.0.0" if norm_ip != "0.0.0.0" else "127.0.0.1"
            re_peer = _probe_socket_bind(peer_ip, port_int, reuse_addr=True)
            if re_peer is not None and re_peer.errno == errno.EADDRINUSE:
                return _probe_error_result(norm_ip, port_int, re_peer)
            if norm_ip == "0.0.0.0":
                rows = _host_tcp_listeners_for_port(port_int)
                if rows is not None and any(_host_ips_overlap("0.0.0.0", hip) for _, hip in rows):
                    return _probe_error_result(norm_ip, port_int, exc)
    return {
        "available": True,
        "bind_ip": norm_ip,
        "port": port_int,
        "errno": None,
        "reason": "available",
    }


def _parse_bind_spec(raw, *, flag_name="--exempt-binding", min_port=1):
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        raise ConfigError("INVALID_VALUE", f"Expected IPv4:PORT for {flag_name}.")
    schema._reject_control(None, raw)
    schema._validate_utf8_string(None, raw)
    host_raw, sep, port_raw = raw.rpartition(":")
    if not sep or not host_raw or not port_raw:
        raise ConfigError("INVALID_VALUE", f"Expected IPv4:PORT for {flag_name}, got {raw!r}.")
    norm_ip = _validate_probe_ipv4(host_raw)
    if len(port_raw) > 5 or not re.fullmatch(r"[1-9][0-9]*", port_raw):
        raise ConfigError("INVALID_VALUE", f"Invalid port in {flag_name}: {port_raw!r}.")
    port_int = _validate_probe_port(int(port_raw), min_port=min_port, max_port=65535)
    return {"bind_ip": norm_ip, "port": port_int, "source": "explicit"}


def _normalize_exempt_bindings(exempt_bindings):
    if not exempt_bindings:
        return []
    out = []
    for item in exempt_bindings:
        if isinstance(item, (tuple, list)) and len(item) == 2:
            norm_ip = _validate_probe_ipv4(str(item[0]))
            port_int = _validate_probe_port(int(item[1]), min_port=1, max_port=65535)
            out.append({
                "bind_ip": norm_ip,
                "port": port_int,
                "service": "",
                "container": "",
                "container_id": "",
                "transport": "explicit",
                "pid": None,
            })
        elif isinstance(item, dict):
            norm_ip = _validate_probe_ipv4(str(item.get("bind_ip", "")))
            raw_port = item.get("port")
            if isinstance(raw_port, bool):
                raise ConfigError("INVALID_VALUE", "Exempt port cannot be a boolean.")
            port_int = _validate_probe_port(int(raw_port), min_port=1, max_port=65535)
            raw_pid = item.get("pid")
            out.append({
                "bind_ip": norm_ip,
                "port": port_int,
                "service": str(item.get("service") or ""),
                "container": str(item.get("container") or ""),
                "container_id": str(item.get("container_id") or item.get("container") or ""),
                "transport": str(item.get("transport") or "explicit"),
                "pid": raw_pid if (not isinstance(raw_pid, bool) and isinstance(raw_pid, int) and raw_pid > 0) else None,
            })
        else:
            raise ConfigError("INVALID_VALUE", f"Unsupported exempt binding entry: {item!r}.")
    return out


def _matching_exempt(bind_ip, port, exempt_list, *, docker_bin="docker"):
    port_int = int(port)
    unverified_reason = None
    for entry in exempt_list:
        if entry["port"] != port_int or entry["bind_ip"] not in (bind_ip, "0.0.0.0"):
            continue
        if entry.get("transport") == "host-network":
            status, reason = _verify_host_net_listener_owner(
                bind_ip,
                port_int,
                entry.get("pid"),
                container_id=entry.get("container_id") or entry.get("container"),
                docker_bin=docker_bin,
            )
            if status == "verified":
                return entry, None
            if status == "unverified" and unverified_reason is None:
                unverified_reason = reason
            continue
        return entry, None
    return None, unverified_reason


def _read_safe_regular_text(conf_path, *, max_bytes=_MAX_NGINX_CONF_BYTES):
    if not isinstance(conf_path, str) or not conf_path:
        raise ConfigError("PORT_EXEMPTION_CHECK_FAILED", "Nginx config mount path must be non-empty.")
    schema._reject_control("deployment.deploy_dir", conf_path)
    schema._validate_utf8_string("deployment.deploy_dir", conf_path)
    try:
        checked = schema._assert_no_symlink_path(conf_path)
        lstat_res = os.lstat(checked)
    except ConfigError as exc:
        raise ConfigError("PORT_EXEMPTION_CHECK_FAILED", f"Unsafe Nginx config path {conf_path!r}: {exc.message}") from exc
    except OSError as exc:
        raise ConfigError("PORT_EXEMPTION_CHECK_FAILED", f"Cannot inspect Nginx config {conf_path!r}: {exc}") from exc
    if stat.S_ISLNK(lstat_res.st_mode) or not stat.S_ISREG(lstat_res.st_mode):
        raise ConfigError("PORT_EXEMPTION_CHECK_FAILED", f"Nginx config path {conf_path!r} is not a regular file.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(checked, flags)
        fstat_res = os.fstat(fd)
        if not stat.S_ISREG(fstat_res.st_mode):
            raise ConfigError("PORT_EXEMPTION_CHECK_FAILED", f"Nginx config path {conf_path!r} is not a regular file.")
        if fstat_res.st_size > max_bytes:
            raise ConfigError("PORT_EXEMPTION_CHECK_FAILED", f"Nginx config {conf_path!r} exceeds size limit.")
        chunks = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ConfigError("PORT_EXEMPTION_CHECK_FAILED", f"Nginx config {conf_path!r} exceeds size limit.")
            chunks.append(chunk)
        raw = b"".join(chunks)
    except ConfigError:
        raise
    except OSError as exc:
        raise ConfigError("PORT_EXEMPTION_CHECK_FAILED", f"Cannot read Nginx config {conf_path!r}: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError("PORT_EXEMPTION_CHECK_FAILED", f"Nginx config {conf_path!r} is not valid UTF-8.") from exc


def _tokenize_nginx_directives(text, *, strict=False, conf_path="", include_block_closes=False):
    """Tokenize Nginx config text across whitespace, quotes, escapes, `#` comments, and `{}`.`;` blocks."""
    directives = []
    block_stack = []
    cur_tokens = []
    cur_buf = []
    in_token = False
    in_quote = None
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if in_quote is not None:
            if ch == "\\":
                if i + 1 >= n:
                    if strict:
                        raise ConfigError(
                            "INVALID_CONFIG",
                            f"Unterminated escape inside quoted string in Nginx config {conf_path!r}.",
                            key="compose.nginx",
                        )
                    return directives
                cur_buf.append(text[i + 1])
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            else:
                cur_buf.append(ch)
            i += 1
            continue

        if ch == "#" and not in_token:
            nl = text.find("\n", i + 1)
            if nl == -1:
                break
            i = nl + 1
            continue
        if ch in (" ", "\t", "\r", "\n"):
            if in_token:
                cur_tokens.append("".join(cur_buf))
                cur_buf = []
                in_token = False
            i += 1
            continue
        if ch in (";", "{", "}"):
            if in_token:
                cur_tokens.append("".join(cur_buf))
                cur_buf = []
                in_token = False
            block_ctx = block_stack[-1] if block_stack else None
            if cur_tokens:
                directives.append((cur_tokens, ch, block_ctx))
            if ch == "{":
                block_stack.append(cur_tokens[0] if cur_tokens else "")
            elif ch == "}" and block_stack:
                closed_block = block_stack.pop()
                if include_block_closes:
                    directives.append(([], "}", closed_block))
            cur_tokens = []
            i += 1
            continue
        if ch in ("'", '"') and not in_token:
            in_quote = ch
            in_token = True
            i += 1
            continue
        if ch == "\\":
            if i + 1 >= n:
                if strict:
                    raise ConfigError(
                        "INVALID_CONFIG",
                        f"Trailing escape in Nginx config {conf_path!r}.",
                        key="compose.nginx",
                    )
                return directives
            in_token = True
            cur_buf.append(text[i + 1])
            i += 2
            continue
        in_token = True
        cur_buf.append(ch)
        i += 1

    if in_quote is not None:
        if strict:
            raise ConfigError(
                "INVALID_CONFIG",
                f"Unterminated quote in Nginx config {conf_path!r}.",
                key="compose.nginx",
            )
        return directives
    if in_token:
        cur_tokens.append("".join(cur_buf))
    if cur_tokens:
        block_ctx = block_stack[-1] if block_stack else None
        directives.append((cur_tokens, None, block_ctx))
    return directives


def _parse_nginx_port_spec(port_spec):
    """Parse a single port or bounded port range (`lo-hi`, `< 64` ports) from an Nginx `listen` token."""
    if port_spec.isdecimal():
        port_int = int(port_spec)
        return [port_int] if 1 <= port_int <= 65535 else None
    if "-" in port_spec:
        lo_s, hi_s = port_spec.split("-", 1)
        if lo_s.isdecimal() and hi_s.isdecimal():
            lo_i = int(lo_s)
            hi_i = int(hi_s)
            if 1 <= lo_i <= hi_i <= 65535 and (hi_i - lo_i + 1) < 64:
                return list(range(lo_i, hi_i + 1))
    return None


def _parse_nginx_listen_tokens(tokens, term, *, strict=False, conf_path=""):
    """Extract TCP IPv4 `(bind_ip, port)` tuples from one tokenized Nginx `listen` directive."""
    bindings = []

    def _reject(msg):
        if strict:
            raise ConfigError("INVALID_CONFIG", msg, key="compose.nginx")

    if term != ";":
        _reject(f"Unterminated or malformed listen directive in Nginx config {conf_path!r}.")
        return bindings
    if len(tokens) < 2 or not tokens[1]:
        _reject(f"Missing address in listen directive in Nginx config {conf_path!r}.")
        return bindings
    addr_tok = tokens[1]
    params_lower = {p.lower() for p in tokens[2:]}
    if "udp" in params_lower or "quic" in params_lower:
        return bindings
    if addr_tok.startswith("unix:"):
        return bindings

    if addr_tok.startswith("["):
        close_idx = addr_tok.find("]")
        if close_idx == -1:
            _reject(f"Malformed IPv6 listen address {addr_tok!r} in Nginx config {conf_path!r}.")
            return bindings
        host_part = addr_tok[1:close_idx]
        rest = addr_tok[close_idx + 1:]
        try:
            v6 = ipaddress.IPv6Address(host_part)
        except ValueError:
            _reject(f"Unresolvable IPv6 listen address {addr_tok!r} in Nginx config {conf_path!r}.")
            return bindings
        if rest == "":
            ports = [80]
        elif rest.startswith(":") and len(rest) > 1:
            ports = _parse_nginx_port_spec(rest[1:])
        else:
            ports = None
        if ports is None:
            _reject(f"Malformed port in listen address {addr_tok!r} in Nginx config {conf_path!r}.")
            return bindings
        if v6.ipv4_mapped is not None:
            if "ipv6only=off" in params_lower:
                mapped_ip = str(v6.ipv4_mapped)
                bindings.extend((mapped_ip, p) for p in ports)
            else:
                _reject(
                    f"IPv4-mapped IPv6 listen address {addr_tok!r} requires ipv6only=off in Nginx config {conf_path!r}."
                )
        elif v6.is_unspecified and "ipv6only=off" in params_lower:
            bindings.extend(("0.0.0.0", p) for p in ports)
        return bindings

    if ":" in addr_tok:
        host_part, port_part = addr_tok.split(":", 1)
        if not host_part or not port_part or ":" in port_part:
            _reject(f"Malformed TCP listen address {addr_tok!r} in Nginx config {conf_path!r}.")
            return bindings
        ports = _parse_nginx_port_spec(port_part)
        if ports is None:
            _reject(f"Malformed port in TCP listen address {addr_tok!r} in Nginx config {conf_path!r}.")
            return bindings
        if host_part == "*":
            ip_str = "0.0.0.0"
        else:
            try:
                ip_str = str(ipaddress.IPv4Address(host_part))
            except ValueError:
                _reject(f"Unresolvable TCP listen address {addr_tok!r} in Nginx config {conf_path!r}.")
                return bindings
        bindings.extend((ip_str, p) for p in ports)
    else:
        ports = _parse_nginx_port_spec(addr_tok)
        if ports is not None:
            bindings.extend(("0.0.0.0", p) for p in ports)
        else:
            try:
                ip_str = str(ipaddress.IPv4Address(addr_tok))
            except ValueError:
                _reject(f"Unresolvable TCP listen address {addr_tok!r} in Nginx config {conf_path!r}.")
                return bindings
            bindings.append((ip_str, 80))
    return bindings


_NGINX_SEPARATE_BIND_FLAGS = frozenset({"bind", "deferred", "reuseport"})
_NGINX_SEPARATE_BIND_PREFIXES = (
    "setfib=",
    "fastopen=",
    "backlog=",
    "rcvbuf=",
    "sndbuf=",
    "accept_filter=",
    "ipv6only=",
    "so_keepalive=",
)


def _nginx_listen_forces_bind(tokens):
    """Return True if an Nginx `listen` directive includes socket options requiring a distinct `bind()`."""
    for param in tokens[2:]:
        pl = param.lower()
        if pl in _NGINX_SEPARATE_BIND_FLAGS or pl.startswith(_NGINX_SEPARATE_BIND_PREFIXES):
            return True
    return False


def _resolve_nginx_implicit_http_port(raw_user, *, strict=False):
    """Resolve implicit Nginx HTTP `server` default listen port (`80` for root/default, `8000` for non-root numeric UID)."""
    if raw_user is None:
        return 80
    text = str(raw_user).strip()
    if not text:
        return 80
    user_part = text.split(":", 1)[0].strip()
    if user_part == "root":
        return 80
    if user_part.isascii() and user_part.isdigit():
        return 80 if int(user_part) == 0 else 8000
    if strict:
        raise ConfigError(
            "INVALID_CONFIG",
            f"Cannot determine implicit Nginx HTTP listen port for ambiguous startup user {raw_user!r}.",
            key="compose.nginx",
        )
    return None


def _normalize_nginx_instance_sockets(raw_entries):
    """Collapse same-protocol wildcard+specific pairs (unless separate `bind` is forced) while preserving cross-protocol entries."""
    by_proto = {}
    proto_order = []
    for proto_key, ip, port, sep_bind in raw_entries:
        if proto_key not in by_proto:
            by_proto[proto_key] = []
            proto_order.append(proto_key)
        by_proto[proto_key].append((ip, int(port), bool(sep_bind)))
    collapsed = []
    for proto_key in proto_order:
        proto_items = by_proto[proto_key]
        wild_ports = {p for ip, p, _ in proto_items if ip == "0.0.0.0"}
        seen_proto = set()
        for ip, p, sep_bind in proto_items:
            if ip != "0.0.0.0" and p in wild_ports and not sep_bind:
                continue
            if (ip, p) in seen_proto:
                continue
            seen_proto.add((ip, p))
            collapsed.append((ip, p))
    return collapsed


def _parse_nginx_listen_bindings(conf_path, *, strict=False):
    """Extract TCP IPv4 `(bind_ip, port)` tuples from safely opened Nginx directives; in `strict` mode, reject unresolved or malformed TCP `listen` directives."""
    text = _read_safe_regular_text(conf_path)
    bindings = []
    for tokens, term, block_ctx in _tokenize_nginx_directives(text, strict=strict, conf_path=conf_path):
        if tokens[0] == "listen" and block_ctx in (None, "server"):
            bindings.extend(_parse_nginx_listen_tokens(tokens, term, strict=strict, conf_path=conf_path))
    return bindings


def _collect_compose_nginx_mounts(svc_cfg, *, top_configs=None):
    """Return `{normalized_container_dst: host_src_or_None}` mounts declared on Compose `nginx` (`None` marks opaque non-bind mounts)."""
    mounts_by_dst = {}

    def _record_mount(dst, src):
        if src is None:
            mounts_by_dst[dst] = None
        else:
            mounts_by_dst.setdefault(dst, src)

    for vol in svc_cfg.get("volumes") or []:
        if isinstance(vol, dict):
            dst = vol.get("target")
            if isinstance(dst, str) and dst.startswith("/"):
                if (vol.get("type") or "bind") not in ("", "bind"):
                    _record_mount(posixpath.normpath(dst), None)
                else:
                    src = vol.get("source")
                    if isinstance(src, str) and src:
                        _record_mount(posixpath.normpath(dst), src)
        elif isinstance(vol, str) and ":" in vol:
            parts = vol.split(":")
            if len(parts) >= 2 and parts[0] and parts[1].startswith("/"):
                if "/" not in parts[0] and parts[0] not in (".", ".."):
                    _record_mount(posixpath.normpath(parts[1]), None)
                else:
                    _record_mount(posixpath.normpath(parts[1]), parts[0])
    cfg_defs = top_configs if isinstance(top_configs, dict) else {}
    for cfg_item in svc_cfg.get("configs") or []:
        src_name = ""
        raw_tgt = None
        if isinstance(cfg_item, dict):
            raw_src = cfg_item.get("source")
            src_name = str(raw_src).strip() if raw_src is not None else ""
            rt = cfg_item.get("target")
            if isinstance(rt, str) and rt.strip():
                raw_tgt = rt.strip()
        elif isinstance(cfg_item, str) and cfg_item.strip():
            src_name = cfg_item.strip()
        dst_raw = raw_tgt if raw_tgt is not None else (f"/{src_name}" if src_name else "")
        if not dst_raw:
            continue
        dst = posixpath.normpath(dst_raw if dst_raw.startswith("/") else f"/{dst_raw}")
        cfg_spec = cfg_defs.get(src_name) if src_name else None
        if (
            isinstance(cfg_spec, dict)
            and isinstance(cfg_spec.get("file"), str)
            and cfg_spec["file"].strip()
            and not cfg_spec.get("external")
            and "content" not in cfg_spec
            and "environment" not in cfg_spec
        ):
            _record_mount(dst, cfg_spec["file"].strip())
        else:
            _record_mount(dst, None)
    for sec in svc_cfg.get("secrets") or []:
        raw_tgt = None
        src_name = ""
        if isinstance(sec, dict):
            raw_src = sec.get("source")
            src_name = str(raw_src).strip() if raw_src is not None else ""
            rt = sec.get("target")
            if isinstance(rt, str) and rt.strip():
                raw_tgt = rt.strip()
        elif isinstance(sec, str) and sec.strip():
            src_name = sec.strip()
        if raw_tgt is not None:
            dst = posixpath.normpath(raw_tgt if raw_tgt.startswith("/") else posixpath.join("/run/secrets", raw_tgt))
            _record_mount(dst, None)
        elif src_name:
            _record_mount(posixpath.normpath(posixpath.join("/run/secrets", src_name)), None)
    raw_tmpfs = svc_cfg.get("tmpfs")
    if isinstance(raw_tmpfs, str):
        raw_tmpfs = [raw_tmpfs]
    if isinstance(raw_tmpfs, (list, tuple)):
        for item in raw_tmpfs:
            if isinstance(item, str) and item.strip():
                dst_part = item.split(":", 1)[0].strip()
                if dst_part.startswith("/"):
                    _record_mount(posixpath.normpath(dst_part), None)
    vf = svc_cfg.get("volumes_from")
    if (isinstance(vf, (list, tuple)) and len(vf) > 0) or (isinstance(vf, str) and vf.strip()):
        _record_mount("/etc/nginx", None)
    return mounts_by_dst


def _collect_inspect_nginx_mounts(info):
    """Return `{normalized_container_dst: host_src_or_None}` mounts from `docker inspect` JSON (`None` marks opaque non-bind mounts)."""
    mounts_by_dst = {}
    for m in info.get("Mounts") or []:
        if isinstance(m, dict):
            dst = m.get("Destination")
            if isinstance(dst, str) and dst.startswith("/"):
                if m.get("Type") in (None, "", "bind"):
                    src = m.get("Source")
                    if isinstance(src, str) and src:
                        mounts_by_dst[posixpath.normpath(dst)] = src
                else:
                    mounts_by_dst[posixpath.normpath(dst)] = None
    if not mounts_by_dst:
        for b in (info.get("HostConfig") or {}).get("Binds") or []:
            if not isinstance(b, str) or ":" not in b:
                continue
            parts = b.split(":")
            if len(parts) >= 2 and parts[0] and parts[1].startswith("/"):
                mounts_by_dst.setdefault(posixpath.normpath(parts[1]), parts[0])
    return mounts_by_dst


_NGINX_POSIX_GLOB_CLASSES = {
    "alnum": r"0-9A-Za-z",
    "alpha": r"A-Za-z",
    "blank": r"\t ",
    "cntrl": r"\x00-\x1f\x7f",
    "digit": r"0-9",
    "graph": r"\x21-\x7e",
    "lower": r"a-z",
    "print": r"\x20-\x7e",
    "punct": re.escape(r"""!"#$%&'()*+,-./:;<=>?@[\]^_`{|}~"""),
    "space": r"\t\n\x0b\x0c\r ",
    "upper": r"A-Z",
    "xdigit": r"0-9A-Fa-f",
}


def _compile_nginx_glob_segment(pseg, *, strict=False):
    """Compile a single POSIX/Nginx glob path component into a anchored `re.Pattern`, or fail closed in `strict` mode."""
    parts = ["^"]
    i = 0
    n = len(pseg)
    while i < n:
        ch = pseg[i]
        if ch == "*":
            parts.append(".*")
            i += 1
        elif ch == "?":
            parts.append(".")
            i += 1
        elif ch == "\\":
            if i + 1 < n:
                parts.append(re.escape(pseg[i + 1]))
                i += 2
            else:
                parts.append(re.escape(ch))
                i += 1
        elif ch == "[":
            j = i + 1
            neg = False
            if j < n and pseg[j] in ("!", "^"):
                neg = True
                j += 1
            cls_items = []
            prev_plain = False
            if j < n and pseg[j] == "]":
                cls_items.append(r"\]")
                prev_plain = True
                j += 1
            while j < n and pseg[j] != "]":
                if pseg[j] == "[":
                    if j + 1 < n and pseg[j + 1] == ":":
                        end_c = pseg.find(":]", j + 2)
                        if end_c != -1:
                            cname = pseg[j + 2 : end_c]
                            if cname in _NGINX_POSIX_GLOB_CLASSES:
                                cls_items.append(_NGINX_POSIX_GLOB_CLASSES[cname])
                                prev_plain = False
                                j = end_c + 2
                                continue
                            if strict:
                                raise ConfigError(
                                    "INVALID_CONFIG",
                                    f"Unsupported POSIX character class [:{cname}:] in Nginx include pattern {pseg!r}.",
                                    key="compose.nginx",
                                )
                            return None
                    if j + 1 < n and pseg[j + 1] in (".", "="):
                        if strict:
                            raise ConfigError(
                                "INVALID_CONFIG",
                                f"Unsupported Nginx glob bracket expression in pattern {pseg!r}.",
                                key="compose.nginx",
                            )
                        return None
                    cls_items.append(r"\[")
                    prev_plain = True
                    j += 1
                elif pseg[j] == "\\":
                    if j + 1 < n:
                        cls_items.append(re.escape(pseg[j + 1]))
                        prev_plain = True
                        j += 2
                    else:
                        cls_items.append(r"\\")
                        prev_plain = True
                        j += 1
                elif pseg[j] == "-" and prev_plain and j + 1 < n and pseg[j + 1] != "]":
                    cls_items.append("-")
                    prev_plain = False
                    j += 1
                else:
                    cls_items.append(re.escape(pseg[j]))
                    prev_plain = True
                    j += 1
            if j >= n or pseg[j] != "]":
                if strict:
                    raise ConfigError(
                        "INVALID_CONFIG",
                        f"Unclosed character class in Nginx include pattern {pseg!r}.",
                        key="compose.nginx",
                    )
                parts.append(r"\[")
                i += 1
                continue
            if not cls_items:
                return None
            parts.append(("[^" if neg else "[") + "".join(cls_items) + "]")
            i = j + 1
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append(r"\Z")
    try:
        return re.compile("".join(parts), re.DOTALL)
    except re.error as exc:
        if strict:
            raise ConfigError(
                "INVALID_CONFIG",
                f"Invalid Nginx glob pattern {pseg!r}: {exc}.",
                key="compose.nginx",
            ) from exc
        return None


def _nginx_glob_match(cont_path, norm_pat, *, strict=False):
    """Match normalized container paths using Nginx `glob(3)` rules (component-wise; `*` never crosses `/` or matches leading `.`)."""
    path_parts = cont_path.split("/")
    pat_parts = norm_pat.split("/")
    if len(path_parts) != len(pat_parts):
        if strict:
            for pseg in pat_parts:
                _compile_nginx_glob_segment(pseg, strict=True)
        return False
    for seg, pseg in zip(path_parts, pat_parts):
        rx = _compile_nginx_glob_segment(pseg, strict=strict)
        if rx is None:
            return False
        if seg.startswith(".") and not pseg.startswith("."):
            return False
        if rx.match(seg) is None:
            return False
    return True


def _nginx_owner_mount(cont_path, mounts_by_dst):
    """Return the most-specific declared mount destination covering `cont_path` whose host path exists (or opaque non-bind mount), or `None`."""
    best_dst = None
    for dst, src in mounts_by_dst.items():
        if src is not None and (not src or not os.path.lexists(src)):
            continue
        dst_prefix = "/" if dst == "/" else dst.rstrip("/") + "/"
        if cont_path == dst or cont_path.startswith(dst_prefix):
            if best_dst is None or len(dst) > len(best_dst):
                best_dst = dst
    return best_dst


def _resolve_nginx_include_mounts(pattern, mounts_by_dst, *, strict=False, conf_path="", base_dir="/etc/nginx"):
    """Resolve an Nginx `include` pattern against declared host bind mounts safely and deterministically."""
    if not isinstance(pattern, str) or not pattern or "$" in pattern:
        if strict:
            raise ConfigError(
                "INVALID_CONFIG",
                f"Unresolvable Nginx include pattern {pattern!r} in {conf_path!r}.",
                key="compose.nginx",
            )
        return [], False
    norm_pat = posixpath.normpath(pattern if pattern.startswith("/") else posixpath.join(base_dir or "/etc/nginx", pattern))
    if strict:
        for pseg in norm_pat.split("/"):
            _compile_nginx_glob_segment(pseg, strict=True)
    if norm_pat in _NGINX_NON_LISTENER_BUILTINS and _nginx_owner_mount(norm_pat, mounts_by_dst) is None:
        return [], True

    pat_parts = norm_pat.split("/")
    matches = []
    seen_dst = set()
    covered_by_mount_dir = False
    for dst, src in sorted(mounts_by_dst.items()):
        if src is None:
            dst_prefix = "/" if dst == "/" else dst.rstrip("/") + "/"
            dst_parts = dst.split("/")
            has_glob = any(ch in norm_pat for ch in ("*", "?", "["))
            overlaps_opaque = (
                norm_pat == dst
                or norm_pat.startswith(dst_prefix)
                or _nginx_glob_match(dst, norm_pat, strict=strict)
                or (len(dst_parts) < len(pat_parts) and _nginx_glob_match(dst, "/".join(pat_parts[:len(dst_parts)]), strict=strict))
            )
            if overlaps_opaque and (has_glob or _nginx_owner_mount(norm_pat, mounts_by_dst) == dst):
                if strict:
                    raise ConfigError(
                        "INVALID_CONFIG",
                        f"Non-bind mount at {dst!r} shadows Nginx include {pattern!r}.",
                        key="compose.nginx",
                    )
                return [], False
            continue
        if not src or not os.path.lexists(src):
            continue
        if os.path.isdir(src):
            dst_prefix = "/" if dst == "/" else dst.rstrip("/") + "/"
            dst_parts = dst.split("/")
            dir_owns_glob_root = norm_pat == dst or norm_pat.startswith(dst_prefix)
            dir_matches_prefix = dir_owns_glob_root or (
                len(dst_parts) < len(pat_parts)
                and _nginx_glob_match(dst, "/".join(pat_parts[:len(dst_parts)]), strict=strict)
            )
            if dir_matches_prefix:
                try:
                    checked_dir = schema._assert_no_symlink_path(src)
                    dir_stat = os.lstat(checked_dir)
                except ConfigError as exc:
                    raise ConfigError(
                        "PORT_EXEMPTION_CHECK_FAILED",
                        f"Unsafe Nginx config directory {src!r}: {exc.message}",
                    ) from exc
                except OSError as exc:
                    raise ConfigError(
                        "PORT_EXEMPTION_CHECK_FAILED",
                        f"Cannot inspect Nginx config directory {src!r}: {exc}",
                    ) from exc
                if stat.S_ISLNK(dir_stat.st_mode) or not stat.S_ISDIR(dir_stat.st_mode):
                    raise ConfigError(
                        "PORT_EXEMPTION_CHECK_FAILED",
                        f"Nginx config mount path {src!r} is not a regular directory.",
                    )
                if dir_owns_glob_root:
                    covered_by_mount_dir = True
                scanned = 0
                stack = [(checked_dir, "", 0)]
                while stack:
                    cur_host, rel_dir, d_depth = stack.pop(0)
                    try:
                        names = sorted(os.listdir(cur_host))
                    except OSError as exc:
                        raise ConfigError(
                            "PORT_EXEMPTION_CHECK_FAILED",
                            f"Cannot list Nginx config directory {cur_host!r}: {exc}",
                        ) from exc
                    for name in names:
                        scanned += 1
                        if scanned > 128:
                            if strict:
                                raise ConfigError(
                                    "INVALID_CONFIG",
                                    f"Nginx config directory {src!r} exceeds include scan limit.",
                                    key="compose.nginx",
                                )
                            return sorted(matches, key=lambda item: item[1]), bool(matches)
                        child_host = os.path.join(cur_host, name)
                        rel_posix = name if not rel_dir else posixpath.join(rel_dir, name)
                        cont_path = posixpath.normpath(posixpath.join(dst, rel_posix))
                        cont_parts = cont_path.split("/")
                        is_direct_match = _nginx_glob_match(cont_path, norm_pat, strict=strict)
                        is_prefix_dir = (
                            len(cont_parts) < len(pat_parts)
                            and _nginx_glob_match(cont_path, "/".join(pat_parts[:len(cont_parts)]), strict=strict)
                        )
                        if os.path.islink(child_host):
                            if _nginx_owner_mount(cont_path, mounts_by_dst) == dst and (is_direct_match or is_prefix_dir):
                                if strict:
                                    raise ConfigError(
                                        "INVALID_CONFIG",
                                        f"Symlink entry matched by Nginx include is not allowed: {child_host!r}.",
                                        key="compose.nginx",
                                    )
                            continue
                        if os.path.isdir(child_host):
                            if is_prefix_dir:
                                if d_depth < 4:
                                    stack.append((child_host, rel_posix, d_depth + 1))
                                elif _nginx_owner_mount(cont_path, mounts_by_dst) == dst:
                                    if strict:
                                        raise ConfigError(
                                            "INVALID_CONFIG",
                                            f"Nginx config directory {src!r} exceeds include depth limit.",
                                            key="compose.nginx",
                                        )
                                    return sorted(matches, key=lambda item: item[1]), bool(matches)
                            continue
                        if is_direct_match and _nginx_owner_mount(cont_path, mounts_by_dst) == dst and cont_path not in seen_dst:
                            seen_dst.add(cont_path)
                            matches.append((child_host, cont_path))
        elif _nginx_glob_match(dst, norm_pat, strict=strict) and _nginx_owner_mount(dst, mounts_by_dst) == dst and dst not in seen_dst:
            seen_dst.add(dst)
            matches.append((src, dst))

    matches.sort(key=lambda item: item[1])
    if matches:
        return matches, True
    if covered_by_mount_dir and any(ch in norm_pat for ch in ("*", "?", "[")):
        return [], True
    return [], False


def _parse_nginx_command(argv, *, strict=False):
    """Parse host-network `nginx` entrypoint/command argv into `(root_conf, explicit_root, conf_prefix, g_directives)` or fail closed."""
    def _fail(msg):
        if strict:
            raise ConfigError("INVALID_CONFIG", msg, key="compose.nginx")
        return None

    if not argv:
        return _fail("Empty host-network Nginx command.")
    idx = _peel_init_wrapper_prefix(argv)
    if idx >= len(argv):
        return _fail("Incomplete host-network Nginx wrapper command.")
    if os.path.basename(argv[idx]) == "docker-entrypoint.sh":
        idx += 1
        if idx >= len(argv):
            return _fail("Incomplete host-network Nginx entrypoint command.")
    if os.path.basename(argv[idx]) not in ("nginx", "nginx-debug"):
        return _fail("Unsupported host-network Nginx command.")
    idx += 1

    prefix = "/etc/nginx"
    conf_arg = None
    g_directive = None
    while idx < len(argv):
        tok = argv[idx]
        if not tok.startswith("-") or len(tok) < 2:
            return _fail("Unsupported host-network Nginx argument.")
        flag = tok[1]
        if flag not in ("c", "p", "g", "e"):
            return _fail("Unsupported host-network Nginx flag.")
        if len(tok) > 2:
            val = tok[2:]
            idx += 1
        else:
            if idx + 1 >= len(argv):
                return _fail("Missing value for host-network Nginx flag.")
            val = argv[idx + 1]
            idx += 2
        if flag == "c":
            if not val or "$" in val or any(ch in val for ch in ("*", "?", "[")):
                return _fail("Unsupported host-network Nginx config path.")
            conf_arg = val
        elif flag == "p":
            if not val or not val.startswith("/") or "$" in val:
                return _fail("Unsupported host-network Nginx prefix.")
            prefix = posixpath.normpath(val)
        elif flag == "g":
            g_directive = val

    if conf_arg is not None:
        root_conf = posixpath.normpath(conf_arg if conf_arg.startswith("/") else posixpath.join(prefix, conf_arg))
    else:
        root_conf = "/etc/nginx/nginx.conf"
    explicit_root = root_conf != "/etc/nginx/nginx.conf"
    conf_prefix = posixpath.dirname(root_conf) or "/"
    g_directives = (g_directive,) if g_directive else ()
    return (root_conf, explicit_root, conf_prefix, g_directives)


def _parse_nginx_mounted_bindings(
    mounts_by_dst,
    *,
    strict=False,
    root_conf="/etc/nginx/nginx.conf",
    explicit_root=False,
    conf_prefix=None,
    g_directives=(),
    raw_user=None,
):
    """Traverse mounted Nginx root configs and bounded `include` files, returning `(bindings, has_root_config)`."""
    raw_entries = []
    visited = {}
    eff_base_dir = conf_prefix if conf_prefix is not None else (posixpath.dirname(root_conf) or "/")
    has_root_config = False
    ambiguous_implicit = False
    has_incomplete_include = False

    def _parse_text(text, src_label, initial_ctx, initial_proto, depth, server_stack):
        nonlocal has_root_config, ambiguous_implicit, has_incomplete_include
        block_stack = []
        proto_stack = [initial_proto] if initial_proto else []
        saw_listen_here = False
        for tokens, term, _ in _tokenize_nginx_directives(
            text, strict=strict, conf_path=src_label, include_block_closes=True
        ):
            if term == "}" and not tokens:
                if block_stack:
                    _, pushed_proto, pushed_srv = block_stack.pop()
                    if pushed_proto:
                        proto_stack.pop()
                    if pushed_srv is not None:
                        srv_state = server_stack.pop()
                        if not srv_state["has_listen"]:
                            imp_port = _resolve_nginx_implicit_http_port(raw_user, strict=strict)
                            if imp_port is None:
                                ambiguous_implicit = True
                            else:
                                raw_entries.append(("http", "0.0.0.0", imp_port, False))
                                if not strict:
                                    has_root_config = True
                continue
            cur_block = block_stack[-1][0] if block_stack else initial_ctx
            cur_proto = proto_stack[-1] if proto_stack else None
            if term == "{" and tokens and tokens[0] not in ("listen", "include"):
                bname = tokens[0]
                pushed_proto = bname in ("http", "stream", "mail")
                if pushed_proto:
                    proto_stack.append(bname)
                pushed_srv = None
                if bname == "server" and cur_proto == "http":
                    pushed_srv = {"has_listen": False}
                    server_stack.append(pushed_srv)
                block_stack.append((bname, pushed_proto, pushed_srv))
                continue
            if term == "{" and tokens:
                block_stack.append((tokens[0], False, None))
            if tokens[0] == "listen" and cur_block in (None, "server"):
                saw_listen_here = True
                if server_stack:
                    server_stack[-1]["has_listen"] = True
                parsed = _parse_nginx_listen_tokens(tokens, term, strict=strict, conf_path=src_label)
                if parsed:
                    if not strict:
                        has_root_config = True
                    sep_bind = _nginx_listen_forces_bind(tokens)
                    base_proto = cur_proto if cur_proto in ("stream", "mail") else "http"
                    proto_key = f"{base_proto}_v6" if len(tokens) >= 2 and tokens[1].startswith("[") else base_proto
                    for ip, p in parsed:
                        raw_entries.append((proto_key, ip, p, bool(ip != "0.0.0.0" and sep_bind)))
            elif tokens[0] == "include" and cur_block in (None, "http", "stream", "mail", "server"):
                if term != ";" or len(tokens) != 2 or not tokens[1]:
                    if strict:
                        raise ConfigError(
                            "INVALID_CONFIG",
                            f"Malformed include directive in Nginx config {src_label!r}.",
                            key="compose.nginx",
                        )
                    continue
                inc_matches, inc_resolved = _resolve_nginx_include_mounts(
                    tokens[1], mounts_by_dst, strict=strict, conf_path=src_label, base_dir=eff_base_dir
                )
                if not inc_resolved:
                    if strict:
                        raise ConfigError(
                            "INVALID_CONFIG",
                            f"Unresolved Nginx include {tokens[1]!r} in {src_label!r} does not match any declared container mount.",
                            key="compose.nginx",
                        )
                    continue
                if strict:
                    norm_inc = posixpath.normpath(
                        tokens[1] if tokens[1].startswith("/") else posixpath.join(eff_base_dir or "/etc/nginx", tokens[1])
                    )
                    if (
                        (
                            _nginx_glob_match("/etc/nginx/conf.d/default.conf", norm_inc, strict=True)
                            and _nginx_owner_mount("/etc/nginx/conf.d/default.conf", mounts_by_dst) is None
                        )
                        or (
                            _nginx_glob_match("/etc/nginx/nginx.conf", norm_inc, strict=True)
                            and _nginx_owner_mount("/etc/nginx/nginx.conf", mounts_by_dst) is None
                        )
                    ):
                        has_incomplete_include = True
                if inc_matches and not strict:
                    has_root_config = True
                for inc_src, inc_dst in inc_matches:
                    child_had_listen = _parse_file(inc_src, inc_dst, cur_block, cur_proto, depth + 1, server_stack)
                    if child_had_listen:
                        saw_listen_here = True
                        if server_stack:
                            server_stack[-1]["has_listen"] = True
        return saw_listen_here

    def _parse_file(src, dst, initial_ctx, initial_proto, depth, server_stack):
        if depth > _MAX_NGINX_INCLUDE_DEPTH or len(visited) >= _MAX_NGINX_INCLUDE_FILES:
            if strict:
                raise ConfigError(
                    "INVALID_CONFIG",
                    f"Nginx include hierarchy starting from {dst!r} exceeds depth or file limit.",
                    key="compose.nginx",
                )
            return False
        text = _read_safe_regular_text(src)
        visit_key = (os.path.realpath(src), initial_ctx, initial_proto)
        if visit_key in visited:
            return visited[visit_key]
        visited[visit_key] = False
        had_listen = _parse_text(text, src, initial_ctx, initial_proto, depth, server_stack)
        visited[visit_key] = had_listen
        return had_listen

    root_matches, _ = _resolve_nginx_include_mounts(root_conf, mounts_by_dst, strict=strict, base_dir=eff_base_dir)
    if root_matches:
        has_root_config = True
        root_src, root_dst = root_matches[0]
        _parse_file(root_src, root_dst, None, None, 0, [])
    elif explicit_root:
        if strict:
            raise ConfigError(
                "INVALID_CONFIG",
                "Selected host-network Nginx config path does not match any readable declared container mount.",
                key="compose.nginx",
            )
        return [], True
    elif _nginx_owner_mount(root_conf, mounts_by_dst) is not None:
        if strict:
            raise ConfigError(
                "INVALID_CONFIG",
                "Mounted directory shadows '/etc/nginx/nginx.conf' without providing a readable root Nginx config.",
                key="compose.nginx",
            )
        return [], True
    else:
        confd_matches, _ = _resolve_nginx_include_mounts(
            "/etc/nginx/conf.d/*.conf", mounts_by_dst, strict=strict, base_dir="/etc/nginx"
        )
        has_root_config = (
            _nginx_owner_mount("/etc/nginx/conf.d/default.conf", mounts_by_dst) is not None
            if strict
            else bool(confd_matches)
        )
        for root_src, root_dst in confd_matches:
            _parse_file(root_src, root_dst, "http", "http", 0, [])
    try:
        for g_text in g_directives:
            if g_text:
                _parse_text(g_text, "-g", None, None, 0, [])
    except ConfigError as exc:
        if strict:
            raise ConfigError(
                "INVALID_CONFIG",
                "Unsupported or unresolved directive in host-network Nginx -g command.",
                key="compose.nginx",
            ) from exc
        return [], True
    if ambiguous_implicit:
        return [], True
    return _normalize_nginx_instance_sockets(raw_entries), (has_root_config and not has_incomplete_include)


def _normalize_ipv4_host_ip(raw_ip):
    """Normalize an explicit/published IPv4 host bind address strictly (never maps IPv6 `::` to IPv4)."""
    text = str(raw_ip or "").strip()
    if text in ("", "0.0.0.0"):
        return "0.0.0.0"
    try:
        return str(ipaddress.IPv4Address(text))
    except ValueError:
        return None


def _normalize_listener_host_ip(raw_ip):
    """Normalize live socket listener addresses (treats dual-stack `::` / `*` as overlapping IPv4 `0.0.0.0`)."""
    text = str(raw_ip or "").strip()
    if text in ("*", "0.0.0.0", "::", "[::]"):
        return "0.0.0.0"
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        return str(ipaddress.IPv4Address(text))
    except ValueError:
        return None


def _normalize_authority_for_compare(raw_path):
    try:
        text = str(raw_path or "").strip()
        if not text:
            return ""
        schema._reject_control(None, text)
        schema._validate_utf8_string(None, text)
        real = os.path.realpath(os.path.abspath(text))
        return _compare_path_key(real)
    except (ConfigError, OSError, ValueError):
        return None


_MEGA2_NON_LISTENER_TOP_SUBCMDS = frozenset(
    {"config", "debug", "authz-audit", "authz", "path", "import-repo", "traces"}
)
_MEGA2_NON_LISTENER_SERVICE_SUBCMDS = frozenset({"init", "native-publication-init"})
_MEGA2_INIT_WRAPPER_BINS = frozenset({"tini", "dumb-init", "docker-init", "catatonit"})


def _effective_mega2_argv(cmd_raw, entrypoint_raw=None):
    """Combine container `entrypoint` and `command` into effective argv consistently across Compose and inspect."""
    ep_argv = _command_argv(entrypoint_raw) if entrypoint_raw is not None else []
    cmd_argv = _command_argv(cmd_raw) if cmd_raw is not None else []
    return ep_argv + cmd_argv


def _parse_env_option_token(tok, next_tok):
    """Parse one `env` option token into `(consumed_next, is_split_string, actions)`."""
    if tok == "-":
        return (False, False, [("clear", None)])
    if tok.startswith("--"):
        opt_body = tok[2:]
        if "=" in opt_body:
            opt_name, opt_val = opt_body.split("=", 1)
            if opt_name and "split-string".startswith(opt_name):
                return (False, True, [])
            if opt_name and "unset".startswith(opt_name):
                return (False, False, [("u", opt_val)])
            if opt_name and "chdir".startswith(opt_name):
                return (False, False, [("C", opt_val)])
            return (False, False, [])
        if opt_body and "split-string".startswith(opt_body):
            return (False, True, [])
        if opt_body and "ignore-environment".startswith(opt_body):
            return (False, False, [("clear", None)])
        if opt_body and "unset".startswith(opt_body):
            return (True, False, [("u", next_tok)]) if next_tok is not None else (False, False, [])
        if opt_body and "chdir".startswith(opt_body):
            return (True, False, [("C", next_tok)]) if next_tok is not None else (False, False, [])
        if opt_body and "argv0".startswith(opt_body):
            return (True, False, [("a", next_tok)]) if next_tok is not None else (False, False, [])
        return (False, False, [])
    if tok.startswith("-") and len(tok) > 1:
        consumed_next = False
        actions = []
        for ci, ch in enumerate(tok[1:]):
            if ch == "S":
                return (False, True, [])
            if ch == "i":
                actions.append(("clear", None))
            elif ch in ("u", "C", "a"):
                rest = tok[2 + ci:]
                if rest:
                    actions.append((ch, rest))
                elif next_tok is not None:
                    actions.append((ch, next_tok))
                    consumed_next = True
                break
        return (consumed_next, False, actions)
    return (False, False, [])


def _peel_init_wrapper_prefix(argv):
    """Return the argv index after peeling recognized init/env wrapper prefixes (`tini`, `dumb-init`, `docker-init`, `catatonit`, `env`)."""
    idx = 0
    while idx < len(argv):
        base = os.path.basename(argv[idx])
        if base in _MEGA2_INIT_WRAPPER_BINS:
            idx += 1
            while idx < len(argv):
                tok = argv[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-e", "-p", "-r", "--rewrite"):
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                break
            continue
        if base == "env":
            idx += 1
            while idx < len(argv):
                tok = argv[idx]
                if tok == "--":
                    idx += 1
                    while idx < len(argv) and "=" in argv[idx] and not argv[idx].startswith("="):
                        idx += 1
                    break
                if tok.startswith("-"):
                    consumed_next, is_split_string, _ = _parse_env_option_token(
                        tok, argv[idx + 1] if idx + 1 < len(argv) else None
                    )
                    if is_split_string:
                        return 0
                    idx += 2 if consumed_next else 1
                    continue
                if "=" in tok and not tok.startswith("="):
                    idx += 1
                    continue
                break
            continue
        break
    return idx


def _rewrite_mega2_command_for_entrypoint(ep_argv, base_cmd, desired_service_args):
    """Rewrite `mega2` `command` preserving any recognized `entrypoint` prefix, or raise INVALID_VALUE."""
    prefix = base_cmd[: base_cmd.index("service")] if "service" in base_cmd else []
    if not ep_argv:
        return prefix + list(desired_service_args)
    idx = _peel_init_wrapper_prefix(ep_argv)
    if idx < len(ep_argv) and os.path.basename(ep_argv[idx]) in ("mega2", "mega"):
        idx += 1
        while idx < len(ep_argv):
            tok = ep_argv[idx]
            if tok in ("-c", "--config", "--profile"):
                if idx + 1 >= len(ep_argv):
                    raise ConfigError(
                        "INVALID_VALUE",
                        "Cannot rewrite mega2 command when entrypoint ends with an incomplete global option.",
                        key="ports.mega2_http",
                    )
                idx += 2
                continue
            if tok.startswith(("--config=", "--profile=")) or (tok.startswith("-c") and len(tok) > 2):
                idx += 1
                continue
            break
    tail = ep_argv[idx:]
    if not tail:
        return prefix + list(desired_service_args)
    if tail == ["service"]:
        return list(desired_service_args[1:])
    if len(tail) == 2 and tail[0] == "service" and tail == list(desired_service_args[:2]):
        return list(desired_service_args[2:])
    raise ConfigError(
        "INVALID_VALUE",
        "Cannot rewrite mega2 command without modifying service entrypoint.",
        key="ports.mega2_http",
    )


def _parse_mega2_service_cmd_with_meta(argv, *, strict=False):
    """Parse `mega2 service {http,ssh,multi}` argv into `(bindings, declares_complete_roles)`."""
    if not argv:
        return [], False
    idx = _peel_init_wrapper_prefix(argv)
    if idx >= len(argv):
        return [], False
    if (
        argv[idx] not in ("service", "--")
        and not argv[idx].startswith("-")
        and os.path.basename(argv[idx]) in ("mega2", "mega")
    ):
        idx += 1

    start_idx = idx
    service_idx = None
    other_subcmd = None
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--":
            break
        if tok in ("-c", "--config", "--profile"):
            idx += 2
            continue
        if tok.startswith(("--config=", "--profile=")) or (tok.startswith("-c") and len(tok) > 2):
            idx += 1
            continue
        if (
            tok in ("--host", "-p", "--port", "--ssh-port")
            or tok.startswith(("--host=", "--port=", "-p=", "--ssh-port="))
            or (tok.startswith("-p") and len(tok) > 2)
        ):
            break
        if tok.startswith("-"):
            idx += 1
            continue
        if tok == "service":
            service_idx = idx
            break
        other_subcmd = tok
        break

    if service_idx is not None:
        if service_idx + 1 >= len(argv):
            return [], True
        subcmd = argv[service_idx + 1]
        if subcmd in _MEGA2_NON_LISTENER_SERVICE_SUBCMDS:
            return [], True
        if subcmd not in ("http", "ssh", "multi"):
            return [], False
        rest = argv[service_idx + 2 :]
        declares_complete = True
    elif other_subcmd is not None:
        if other_subcmd in _MEGA2_NON_LISTENER_TOP_SUBCMDS:
            return [], True
        return [], False
    else:
        subcmd = None
        rest = argv[start_idx:]
        declares_complete = False

    host_raw = None
    http_raw = None
    ssh_raw = None
    http_seen = False
    ssh_seen = False
    positionals = []
    after_dd = False
    i = 0
    while i < len(rest):
        tok = rest[i]
        if after_dd:
            positionals.append(tok)
            i += 1
        elif tok == "--":
            after_dd = True
            i += 1
        elif tok in ("-c", "--config", "--profile"):
            i += 2
        elif tok == "--host":
            if i + 1 < len(rest):
                host_raw = rest[i + 1]
                i += 2
            elif strict:
                raise ConfigError(
                    "INVALID_CONFIG",
                    "Missing value for --host in service 'mega2' command.",
                    key="compose.mega2",
                )
            else:
                return [], declares_complete
        elif tok.startswith("--host="):
            host_raw = tok[len("--host=") :]
            i += 1
        elif tok in ("-p", "--port"):
            if http_seen:
                if strict:
                    raise ConfigError(
                        "INVALID_CONFIG",
                        "Duplicate --port/-p argument in host-network service 'mega2'.",
                        key="compose.mega2",
                    )
                return [], declares_complete
            http_seen = True
            if i + 1 < len(rest):
                http_raw = rest[i + 1]
                i += 2
            elif strict:
                raise ConfigError(
                    "INVALID_CONFIG",
                    f"Missing value for {tok} in service 'mega2' command.",
                    key="compose.mega2",
                )
            else:
                return [], declares_complete
        elif tok.startswith("--port="):
            if http_seen:
                if strict:
                    raise ConfigError(
                        "INVALID_CONFIG",
                        "Duplicate --port/-p argument in host-network service 'mega2'.",
                        key="compose.mega2",
                    )
                return [], declares_complete
            http_seen = True
            http_raw = tok[len("--port=") :]
            i += 1
        elif tok.startswith("-p="):
            if http_seen:
                if strict:
                    raise ConfigError(
                        "INVALID_CONFIG",
                        "Duplicate --port/-p argument in host-network service 'mega2'.",
                        key="compose.mega2",
                    )
                return [], declares_complete
            http_seen = True
            http_raw = tok[3:]
            i += 1
        elif tok.startswith("-p") and len(tok) > 2:
            if http_seen:
                if strict:
                    raise ConfigError(
                        "INVALID_CONFIG",
                        "Duplicate --port/-p argument in host-network service 'mega2'.",
                        key="compose.mega2",
                    )
                return [], declares_complete
            http_seen = True
            http_raw = tok[2:]
            i += 1
        elif tok == "--ssh-port":
            if ssh_seen:
                if strict:
                    raise ConfigError(
                        "INVALID_CONFIG",
                        "Duplicate --ssh-port argument in host-network service 'mega2'.",
                        key="compose.mega2",
                    )
                return [], declares_complete
            ssh_seen = True
            if i + 1 < len(rest):
                ssh_raw = rest[i + 1]
                i += 2
            elif strict:
                raise ConfigError(
                    "INVALID_CONFIG",
                    "Missing value for --ssh-port in service 'mega2' command.",
                    key="compose.mega2",
                )
            else:
                return [], declares_complete
        elif tok.startswith("--ssh-port="):
            if ssh_seen:
                if strict:
                    raise ConfigError(
                        "INVALID_CONFIG",
                        "Duplicate --ssh-port argument in host-network service 'mega2'.",
                        key="compose.mega2",
                    )
                return [], declares_complete
            ssh_seen = True
            ssh_raw = tok[len("--ssh-port=") :]
            i += 1
        elif tok.startswith("-"):
            i += 1
        else:
            positionals.append(tok)
            i += 1

    if subcmd == "http":
        http_active = True
        ssh_active = False
    elif subcmd == "ssh":
        http_active = False
        ssh_active = True
    elif subcmd == "multi":
        http_active = "http" in positionals
        ssh_active = http_active and ("ssh" in positionals)
    else:
        http_active = host_raw is not None or http_raw is not None
        ssh_active = "ssh" in positionals

    if not http_active and not ssh_active:
        return [], declares_complete

    host_ip = "127.0.0.1" if host_raw is None else _normalize_ipv4_host_ip(host_raw)
    if host_ip is None:
        if strict:
            raise ConfigError(
                "INVALID_CONFIG",
                "Unresolvable non-IPv4 --host argument in host-network service 'mega2'.",
                key="compose.mega2",
            )
        return [], declares_complete

    bindings = []
    if http_active:
        if http_raw is None:
            bindings.append(("ports.mega2_http", "mega2_http", host_ip, 8000))
        else:
            try:
                http_port = int(
                    _parse_port_range(http_raw, field_name="http_port", service="mega2", allow_range=False)[0]
                )
            except ConfigError as exc:
                if strict:
                    raise ConfigError(
                        "INVALID_CONFIG",
                        "Invalid --port argument in host-network service 'mega2'.",
                        key="compose.mega2",
                    ) from exc
            else:
                bindings.append(("ports.mega2_http", "mega2_http", host_ip, http_port))

    if ssh_active:
        if ssh_raw is None:
            bindings.append(("ports.mega2_ssh", "mega2_ssh", host_ip, 2222))
        else:
            try:
                ssh_port = int(
                    _parse_port_range(ssh_raw, field_name="ssh_port", service="mega2", allow_range=False)[0]
                )
            except ConfigError as exc:
                if strict:
                    raise ConfigError(
                        "INVALID_CONFIG",
                        "Invalid --ssh-port argument in host-network service 'mega2'.",
                        key="compose.mega2",
                    ) from exc
            else:
                bindings.append(("ports.mega2_ssh", "mega2_ssh", host_ip, ssh_port))

    if subcmd is None:
        declares_complete = bool(bindings)
    return bindings, declares_complete


def _parse_mega2_service_cmd(argv, *, strict=False):
    """Parse `mega2 service {http,ssh,multi}` argv (or legacy bare-flag argv) into `(role_key, role_name, host_ip, port)` tuples."""
    return _parse_mega2_service_cmd_with_meta(argv, strict=strict)[0]


def _reconstruct_inspect_argv(cfg, info):
    """Reconstruct effective container argv from `docker inspect` `Entrypoint`/`Cmd`/`Args`."""
    ep_raw = cfg.get("Entrypoint")
    cfg_cmd = cfg.get("Cmd")
    if isinstance(cfg_cmd, list) and cfg_cmd:
        return _effective_mega2_argv(cfg_cmd, ep_raw if isinstance(ep_raw, list) else None)
    if isinstance(ep_raw, list) and ep_raw:
        args_raw = info.get("Args")
        if isinstance(args_raw, list) and args_raw:
            # Docker's info["Args"] already includes Entrypoint[1:] + Cmd.
            ep_tail = [str(x) for x in ep_raw[1:]]
            args_list = [str(x) for x in args_raw]
            if ep_tail and args_list[: len(ep_tail)] == ep_tail:
                return [str(ep_raw[0])] + args_list
            return _effective_mega2_argv(args_raw, ep_raw)
        return _effective_mega2_argv(None, ep_raw)
    return _effective_mega2_argv(info.get("Args"), None)


def _extract_host_service_ports(svc_name, info):
    """Extract live IPv4 (bind_ip, port) listeners for a running Linux network_mode=host service."""
    cfg = info.get("Config") or {}
    env_map = _env_as_dict(cfg.get("Env"))
    results = []
    if svc_name == "mega2":
        try:
            argv = _reconstruct_inspect_argv(cfg, info)
        except ConfigError:
            return results
        if _mega2_mounts_replace_runtime(argv, info=info):
            return results
        for _, _, host_ip, port in _parse_mega2_service_cmd(argv, strict=False):
            results.append((host_ip, port))
    elif svc_name in ("megaui-next", "website-next", "megaui-collab", "website-db-init"):
        argv_override = None
        if cfg.get("Entrypoint") is not None or cfg.get("Cmd") is not None or info.get("Args") is not None:
            try:
                argv_override = _reconstruct_inspect_argv(cfg, info)
            except ConfigError:
                return results
        kind, eff_env, _ = _resolve_megaui_host_invocation(
            svc_name, env_map, cfg.get("Cmd"), cfg.get("Entrypoint"), argv_override=argv_override, info=info
        )
        if kind not in ("server", "server_next_cli"):
            return results
        ep_pair = _resolve_megaui_host_endpoint(
            svc_name, eff_env, raise_on_invalid=False, next_cli=(kind == "server_next_cli")
        )
        if ep_pair is not None:
            results.append(ep_pair)
    elif svc_name == "nginx":
        ep_raw = cfg.get("Entrypoint")
        cfg_cmd = cfg.get("Cmd")
        args_raw = info.get("Args")
        if ep_raw is None and cfg_cmd is None and args_raw is None:
            nx_spec = ("/etc/nginx/nginx.conf", False, "/etc/nginx", ())
        else:
            try:
                argv = _reconstruct_inspect_argv(cfg, info)
            except ConfigError:
                return results
            nx_spec = _parse_nginx_command(argv, strict=False)
            if nx_spec is None:
                return results
        root_conf, explicit_root, conf_prefix, g_directives = nx_spec
        mounts_by_dst = _collect_inspect_nginx_mounts(info)
        mounted_bindings, has_root_config = _parse_nginx_mounted_bindings(
            mounts_by_dst,
            strict=False,
            root_conf=root_conf,
            explicit_root=explicit_root,
            conf_prefix=conf_prefix,
            g_directives=g_directives,
            raw_user=cfg.get("User"),
        )
        if has_root_config:
            results.extend(mounted_bindings)
        else:
            labels = cfg.get("Labels") or {}
            lbl_ip = _normalize_ipv4_host_ip(labels.get("ai.gitmega.bind") or "0.0.0.0")
            if lbl_ip is not None:
                for lbl_key in ("ai.gitmega.web-port", "ai.gitmega.git-port", "ai.gitmega.object-port", "ai.gitmega.ssh-port"):
                    raw_p = str(labels.get(lbl_key) or "").strip()
                    if raw_p.isdecimal() and 1 <= int(raw_p) <= 65535:
                        results.append((lbl_ip, int(raw_p)))
    return results


def discover_project_active_ports(project, *, authority_root=None, docker_bin="docker"):
    """Discover active host TCP (bind_ip, port) bindings held by running containers of `project`."""
    clean_project = resolve_project_name(cli_project=project)
    canon_auth_cmp = None
    if authority_root is not None:
        canon_auth = _canonical_authority_str(authority_root)
        canon_auth_cmp = _normalize_authority_for_compare(canon_auth)

    resolved_docker = docker_bin if os.path.isabs(docker_bin) else shutil.which(docker_bin)
    if not resolved_docker:
        raise ConfigError(
            "PORT_EXEMPTION_CHECK_FAILED",
            f"Cannot verify running containers for project {clean_project!r}: Docker binary {docker_bin!r} was not found.",
            key="deployment.project_name",
        )

    try:
        ps_proc = subprocess.run(
            [resolved_docker, "ps", "-q", "--filter", f"label=com.docker.compose.project={clean_project}"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigError(
            "PORT_EXEMPTION_CHECK_FAILED",
            f"Failed to list running containers for project {clean_project!r}: {exc}",
            key="deployment.project_name",
        ) from exc
    if ps_proc.returncode != 0:
        detail = " ".join((ps_proc.stderr or ps_proc.stdout or "").split())[:240]
        raise ConfigError(
            "PORT_EXEMPTION_CHECK_FAILED",
            f"docker ps failed while checking active ports for project {clean_project!r}" + (f": {detail}" if detail else "."),
            key="deployment.project_name",
        )

    cids = []
    seen_cids = set()
    for line in (ps_proc.stdout or "").splitlines():
        cid = line.strip()
        if cid and cid not in seen_cids:
            seen_cids.add(cid)
            cids.append(cid)
    if not cids:
        return []

    try:
        insp_proc = subprocess.run(
            [resolved_docker, "inspect", *cids],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigError(
            "PORT_EXEMPTION_CHECK_FAILED",
            f"Failed to inspect running containers for project {clean_project!r}: {exc}",
            key="deployment.project_name",
        ) from exc
    if insp_proc.returncode != 0:
        detail = " ".join((insp_proc.stderr or insp_proc.stdout or "").split())[:240]
        raise ConfigError(
            "PORT_EXEMPTION_CHECK_FAILED",
            f"docker inspect failed while checking active ports for project {clean_project!r}" + (f": {detail}" if detail else "."),
            key="deployment.project_name",
        )
    try:
        inspected = json.loads(insp_proc.stdout or "[]")
    except ValueError as exc:
        raise ConfigError(
            "PORT_EXEMPTION_CHECK_FAILED",
            f"docker inspect returned malformed JSON while checking project {clean_project!r}.",
            key="deployment.project_name",
        ) from exc
    if not isinstance(inspected, list):
        raise ConfigError(
            "PORT_EXEMPTION_CHECK_FAILED",
            f"docker inspect returned unexpected structure while checking project {clean_project!r}.",
            key="deployment.project_name",
        )

    discovered = []
    seen = set()

    def _record(bind_ip, port_int, service, container, transport, pid=None, container_id=""):
        key = (bind_ip, port_int, service, container, transport, pid)
        if key not in seen:
            seen.add(key)
            item = {
                "bind_ip": bind_ip,
                "port": port_int,
                "service": service,
                "container": container,
                "container_id": container_id or container,
                "transport": transport,
            }
            if pid is not None:
                item["pid"] = pid
            discovered.append(item)

    eligible = []
    eligible_by_id = {}
    eligible_by_name = {}
    for info in inspected:
        if not isinstance(info, dict):
            continue
        state_obj = info.get("State") or {}
        if state_obj.get("Running") is not True:
            continue
        if bool(state_obj.get("Restarting")) or bool(state_obj.get("Dead")):
            continue
        status_text = str(state_obj.get("Status") or "running").strip().lower()
        if status_text in ("restarting", "exited", "dead", "created", "removing"):
            continue
        cfg = info.get("Config") or {}
        labels = cfg.get("Labels") or {}
        if labels.get("com.docker.compose.project") != clean_project:
            continue
        if str(labels.get("com.docker.compose.oneoff") or "").strip().lower() == "true":
            continue
        if canon_auth_cmp is not None:
            raw_lbl_auth = str(labels.get("com.mega2.authority_root") or "").strip()
            if raw_lbl_auth:
                lbl_cmp = _normalize_authority_for_compare(raw_lbl_auth)
                if lbl_cmp is None or lbl_cmp != canon_auth_cmp:
                    continue
        eligible.append(info)
        raw_cid = str(info.get("Id") or "").strip()
        raw_cname = str(info.get("Name") or "").lstrip("/").strip()
        if raw_cid:
            eligible_by_id[raw_cid] = info
        if raw_cname:
            eligible_by_name[raw_cname] = info

    def _effective_container_is_host(start_info):
        cur_info = start_info
        seen_ids = set()
        while isinstance(cur_info, dict):
            obj_key = id(cur_info)
            if obj_key in seen_ids:
                return False
            seen_ids.add(obj_key)
            cur_mode = str((cur_info.get("HostConfig") or {}).get("NetworkMode") or "").strip()
            if cur_mode == "host":
                return True
            if not cur_mode.startswith("container:"):
                return False
            ref = cur_mode[len("container:") :].strip()
            if not ref:
                return False
            nxt = eligible_by_id.get(ref) or eligible_by_name.get(ref.lstrip("/"))
            if nxt is None and len(ref) >= 12:
                matches = [item for item_id, item in eligible_by_id.items() if item_id.startswith(ref)]
                if len(matches) == 1:
                    nxt = matches[0]
            cur_info = nxt
        return False

    for info in eligible:
        state_obj = info.get("State") or {}
        cfg = info.get("Config") or {}
        labels = cfg.get("Labels") or {}
        cname = str(info.get("Name") or info.get("Id") or "").lstrip("/")
        cid_str = str(info.get("Id") or cname)
        svc_name = str(labels.get("com.docker.compose.service") or "")

        ns_ports = ((info.get("NetworkSettings") or {}).get("Ports")) or {}
        if isinstance(ns_ports, dict):
            for proto_key, entries in ns_ports.items():
                proto_str = str(proto_key or "").lower()
                if not proto_str.endswith("/tcp"):
                    continue
                for item in entries or []:
                    if not isinstance(item, dict):
                        continue
                    raw_ip = item.get("HostIp")
                    if not isinstance(raw_ip, str):
                        continue
                    ip_text = raw_ip.strip()
                    if not ip_text:
                        continue
                    try:
                        norm_ip = str(ipaddress.IPv4Address(ip_text))
                    except ValueError:
                        continue
                    raw_hp_val = item.get("HostPort")
                    if isinstance(raw_hp_val, bool) or not isinstance(raw_hp_val, (str, int)):
                        continue
                    raw_hp = str(raw_hp_val).strip()
                    if not raw_hp.isdecimal():
                        continue
                    hp_int = int(raw_hp)
                    if 1 <= hp_int <= 65535:
                        _record(norm_ip, hp_int, svc_name, cname, "published", container_id=cid_str)

        if _effective_container_is_host(info):
            raw_pid = state_obj.get("Pid")
            if not isinstance(raw_pid, bool) and isinstance(raw_pid, int) and raw_pid > 0:
                for hip, hport in _extract_host_service_ports(svc_name, info):
                    _record(hip, hport, svc_name, cname, "host-network", pid=raw_pid, container_id=cid_str)

    discovered.sort(key=lambda item: (item["port"], item["bind_ip"], item["service"], item["container"]))
    return discovered


def find_available_port(bind_ip, start_port, *, reserved_bindings=(), min_port=1024, max_port=65535, key=None):
    """Find the first free TCP port on `bind_ip`, omitting reserved overlapping (ip, port) pairs."""
    norm_ip = _validate_probe_ipv4(bind_ip)
    min_int = _validate_probe_port(min_port, min_port=1024, max_port=65535, key=key)
    max_int = _validate_probe_port(max_port, min_port=min_int, max_port=65535, key=key)
    start_int = _validate_probe_port(start_port, min_port=min_int, max_port=max_int, key=key)

    reserved = []
    for item in reserved_bindings or ():
        if isinstance(item, (tuple, list)) and len(item) == 2:
            r_ip = _validate_probe_ipv4(str(item[0]))
            r_port = _validate_probe_port(int(item[1]), min_port=1, max_port=65535)
        elif isinstance(item, dict):
            r_ip = _validate_probe_ipv4(str(item.get("bind_ip", "")))
            r_port = _validate_probe_port(int(item.get("port")), min_port=1, max_port=65535)
        else:
            raise ConfigError("INVALID_VALUE", f"Unsupported reserved binding: {item!r}.")
        reserved.append((r_ip, r_port))

    candidates = list(range(start_int + 1, max_int + 1)) + list(range(min_int, start_int))
    for cand in candidates:
        if any(r_port == cand and _host_ips_overlap(norm_ip, r_ip) for r_ip, r_port in reserved):
            continue
        res = probe_tcp_bind(norm_ip, cand)
        if res["available"]:
            return cand
        reason = res["reason"]
        if reason == "addr_not_avail":
            raise ConfigError(
                "BIND_ADDRESS_UNAVAILABLE",
                f"Bind address {norm_ip} is not available on this host ({res.get('detail') or res['errno']}).",
                key=key or "access.bind_ip",
            )
        if reason == "permission_denied":
            raise ConfigError(
                "PORT_BIND_PERMISSION_DENIED",
                f"Permission denied while probing {norm_ip}:{cand} ({res.get('detail') or res['errno']}).",
                key=key,
            )
        if reason != "in_use":
            raise ConfigError(
                "PORT_PROBE_FAILED",
                f"Failed to probe {norm_ip}:{cand} ({res['errno']}: {res.get('detail') or ''}).",
                key=key,
            )
    raise ConfigError(
        "NO_AVAILABLE_PORT",
        f"No available TCP port found on {norm_ip} in range {min_int}..{max_int}.",
        key=key,
    )


def _extract_compose_host_service_bindings_with_meta(svc_name, svc_cfg, *, top_configs=None):
    """Extract host-network Compose `(role_key, role_name, bind_ip, port)` entries and whether the service declares its complete active role set."""
    bindings = []
    if svc_name == "mega2":
        argv = _effective_mega2_argv(svc_cfg.get("command"), svc_cfg.get("entrypoint"))
        if _mega2_mounts_replace_runtime(argv, svc_cfg=svc_cfg):
            return [], False
        return _parse_mega2_service_cmd_with_meta(argv, strict=True)
    elif svc_name in ("megaui-next", "website-next", "megaui-collab", "website-db-init"):
        env_map = _env_as_dict(svc_cfg.get("environment"))
        base_env = (
            {"MEGA_COLLAB_BIND": "0.0.0.0", **env_map}
            if svc_name == "megaui-collab" and "MEGA_COLLAB_BIND" not in env_map
            else env_map
        )
        kind, eff_env, overrides_listener_env = _resolve_megaui_host_invocation(
            svc_name, base_env, svc_cfg.get("command"), svc_cfg.get("entrypoint"), svc_cfg=svc_cfg
        )
        if kind == "non_listening":
            return [], True
        if kind not in ("server", "server_next_cli"):
            return [], False
        host_ip, p_lo = _resolve_megaui_host_endpoint(
            svc_name,
            eff_env,
            raise_on_invalid=True,
            redact_values=overrides_listener_env,
            next_cli=(kind == "server_next_cli"),
        )
        if svc_name == "megaui-collab":
            bindings.append(("ports.collab", "collab", host_ip, p_lo))
        else:
            bindings.append(("ports.web", "web", host_ip, p_lo))
    elif svc_name == "nginx":
        labels = _labels_as_dict(svc_cfg.get("labels"))
        has_gw_labels = bool(labels.get("ai.gitmega.deploy-local.gateway")) or any(
            k in labels
            for k in (
                "ai.gitmega.bind",
                "ai.gitmega.web-port",
                "ai.gitmega.git-port",
                "ai.gitmega.object-port",
                "ai.gitmega.ssh-port",
            )
        )
        if has_gw_labels:
            raw_bind = str(labels.get("ai.gitmega.bind") or "").strip()
            if raw_bind:
                host_ip = _normalize_ipv4_host_ip(raw_bind)
                if host_ip is None:
                    raise ConfigError(
                        "INVALID_CONFIG",
                        f"Unresolvable non-IPv4 ai.gitmega.bind {raw_bind!r} in host-network service {svc_name!r}.",
                        key=f"compose.{svc_name}",
                    )
            else:
                host_ip = "0.0.0.0"
            for lbl_key, role_key, role_name in (
                ("ai.gitmega.web-port", "ports.gateway_web", "gateway_web"),
                ("ai.gitmega.git-port", "ports.gateway_git", "gateway_git"),
                ("ai.gitmega.object-port", "ports.gateway_object", "gateway_object"),
                ("ai.gitmega.ssh-port", "ports.gateway_ssh", "gateway_ssh"),
            ):
                raw_p = str(labels.get(lbl_key) or "").strip()
                if raw_p:
                    p_lo, _ = _parse_port_range(raw_p, field_name=lbl_key, service=svc_name, allow_range=False)
                    bindings.append((role_key, role_name, host_ip, p_lo))
        raw_cmd = svc_cfg.get("command")
        raw_ep = svc_cfg.get("entrypoint")
        if raw_cmd is None and raw_ep is None:
            root_conf, explicit_root, conf_prefix, g_directives = ("/etc/nginx/nginx.conf", False, "/etc/nginx", ())
        else:
            try:
                argv = _effective_mega2_argv(raw_cmd, raw_ep)
            except ConfigError as exc:
                raise ConfigError(
                    "INVALID_CONFIG",
                    f"Service 'nginx' command could not be parsed: {exc.message}",
                    key="compose.nginx",
                ) from exc
            root_conf, explicit_root, conf_prefix, g_directives = _parse_nginx_command(argv, strict=True)
        mounts_by_dst = _collect_compose_nginx_mounts(svc_cfg, top_configs=top_configs)
        if _nginx_has_mounted_startup_hooks(svc_cfg, mounts_by_dst):
            raise ConfigError(
                "INVALID_CONFIG",
                "Host-network nginx service mounts startup hooks under /docker-entrypoint.d or overrides /docker-entrypoint.sh; static port probing cannot evaluate startup hooks.",
                key="compose.nginx",
            )
        remaining_label_pairs = collections.Counter((ip, p) for _, _, ip, p in bindings)
        mounted_bindings, has_complete_config = _parse_nginx_mounted_bindings(
            mounts_by_dst,
            strict=True,
            root_conf=root_conf,
            explicit_root=explicit_root,
            conf_prefix=conf_prefix,
            g_directives=g_directives,
            raw_user=svc_cfg.get("user"),
        )
        for ip, p in mounted_bindings:
            if remaining_label_pairs[(ip, p)] > 0:
                remaining_label_pairs[(ip, p)] -= 1
                continue
            bindings.append((f"compose.nginx.port.{p}", "compose_nginx", ip, p))
        nginx_complete = bool(
            has_complete_config and not _nginx_has_unmounted_envsubst_templates(svc_cfg, mounts_by_dst)
        )
        return bindings, nginx_complete
    return bindings, False


def _extract_compose_host_service_bindings(svc_name, svc_cfg):
    """Extract configured (role_key, role_name, bind_ip, port) entries declared on a host-network Compose service."""
    return _extract_compose_host_service_bindings_with_meta(svc_name, svc_cfg)[0]


def _compose_service_effective_replicas(svc_cfg, *, service_name=""):
    """Return effective replica count for a Compose service (default 1), failing closed on invalid/conflicting counts."""
    def _parse_count(raw_val, field_name):
        if isinstance(raw_val, bool):
            raise ConfigError(
                "INVALID_CONFIG",
                f"Invalid boolean {field_name} for service {service_name or '<unknown>'!r}.",
                key=f"compose.{service_name}" if service_name else None,
            )
        if isinstance(raw_val, int):
            val = raw_val
        elif isinstance(raw_val, str) and raw_val.strip():
            s = raw_val.strip()
            try:
                val = int(s, 10)
            except ValueError as exc:
                raise ConfigError(
                    "INVALID_CONFIG",
                    f"Invalid {field_name} {raw_val!r} for service {service_name or '<unknown>'!r}.",
                    key=f"compose.{service_name}" if service_name else None,
                ) from exc
        else:
            raise ConfigError(
                "INVALID_CONFIG",
                f"Invalid {field_name} {raw_val!r} for service {service_name or '<unknown>'!r}.",
                key=f"compose.{service_name}" if service_name else None,
            )
        if val < 0:
            raise ConfigError(
                "INVALID_CONFIG",
                f"Negative {field_name} {val} for service {service_name or '<unknown>'!r}.",
                key=f"compose.{service_name}" if service_name else None,
            )
        return val

    raw_scale = svc_cfg.get("scale")
    scale_val = _parse_count(raw_scale, "scale") if raw_scale is not None else None
    raw_deploy = svc_cfg.get("deploy")
    rep_val = None
    if isinstance(raw_deploy, dict) and raw_deploy.get("replicas") is not None:
        rep_val = _parse_count(raw_deploy.get("replicas"), "deploy.replicas")
    if scale_val is not None and rep_val is not None and scale_val != rep_val:
        raise ConfigError(
            "INVALID_CONFIG",
            f"Service {service_name or '<unknown>'!r} sets conflicting 'scale' ({scale_val}) and 'deploy.replicas' ({rep_val}).",
            key=f"compose.{service_name}" if service_name else None,
        )
    if scale_val is not None:
        return scale_val
    if rep_val is not None:
        return rep_val
    return 1


def _compose_service_effective_network_mode(services, svc_name):
    """Resolve effective Compose `network_mode`, following active `service:<name>` chains."""
    if not isinstance(services, dict):
        return ""
    seen = set()
    cur = svc_name
    while cur:
        if cur in seen:
            return "container"
        seen.add(cur)
        cfg = services.get(cur)
        if not isinstance(cfg, dict):
            return "container"
        if cur != svc_name and _compose_service_effective_replicas(cfg, service_name=cur) == 0:
            return "container"
        raw_mode = str(cfg.get("network_mode") or "").strip()
        if not raw_mode:
            return ""
        if raw_mode == "host":
            return "host"
        if raw_mode.startswith("service:"):
            target = raw_mode[len("service:") :].strip()
            if not target:
                return "container"
            cur = target
            continue
        if raw_mode.startswith("container:"):
            return "container"
        return raw_mode
    return ""


_MEGAUI_NEXT_ENTRY_SCRIPTS = frozenset(
    ("server.js", "apps/web/server.js", "/app/server.js", "/app/apps/web/server.js")
)
_MEGAUI_SAFE_WORKDIRS = frozenset(("/app", "/app/apps/web", "/app/apps/collab-server"))
_MEGAUI_PROTECTED_RUNTIME_PATHS = (
    "/app",
    "/app/apps",
    "/app/apps/web",
    "/app/apps/web/server.js",
    "/app/apps/collab-server",
    "/app/server.js",
    "/app/packages",
    "/app/node_modules",
    "/app/package.json",
    "/app/pnpm-workspace.yaml",
    "/docker-entrypoint.sh",
    "/usr/local/bin/docker-entrypoint.sh",
    "/usr/local/bin/next",
    "/usr/local/bin/megaui-collab",
    "/usr/local/bin/collab",
    "/usr/local/bin/node",
    "/usr/local/bin/pnpm",
    "/usr/bin/env",
)
_MEGAUI_PROTECTED_PREFIX_TREES = ("/app/apps/collab-server", "/app/packages", "/app/node_modules")
_MEGAUI_SAFE_PRISMA_SUBCOMMANDS = frozenset(
    ("migrate", "generate", "validate", "format", "version", "init", "-v", "--version", "-h", "--help")
)
_MEGAUI_SAFE_PRISMA_DB_SUBCOMMANDS = frozenset(("push", "pull", "seed", "execute", "-h", "--help"))
_MEGAUI_SAFE_DRIZZLE_SUBCOMMANDS = frozenset(
    ("generate", "migrate", "push", "pull", "introspect", "up", "check", "drop", "export", "-v", "--version", "-h", "--help")
)
_WEBSITE_DB_INIT_STOCK_LINES = (
    'node -e "',
    "const { createRequire } = require('module');",
    "const requireFromDb = createRequire('/app/packages/database/package.json');",
    "const { Client } = requireFromDb('pg');",
    '(async () => {',
    'const admin = new Client({ connectionString: process.env.DATABASE_ADMIN_URL });',
    'await admin.connect();',
    'const { rowCount } = await admin.query(\\"SELECT 1 FROM pg_database WHERE datname = \'megaui\'\\");',
    "if (rowCount === 0) await admin.query('CREATE DATABASE megaui');",
    'await admin.end();',
    '})().catch((error) => { console.error(error); process.exit(1); });',
    '"',
    'cd /app/packages/database && pnpm exec drizzle-kit migrate',
)


_WEBSITE_DB_INIT_KRD19_COMMAND = ("node", "--import", "tsx", "/app/packages/database/src/migrate-locked.ts")
_WEBSITE_DB_INIT_KRD19_WRAPPER_SCRIPT = (
    'node -e "\n'
    "const { createRequire } = require('module');\n"
    "const requireFromDb = createRequire('/app/packages/database/package.json');\n"
    "const { Client } = requireFromDb('pg');\n"
    '(async () => {\n'
    'const admin = new Client({ connectionString: process.env.DATABASE_ADMIN_URL });\n'
    'await admin.connect();\n'
    'const { rowCount } = await admin.query(\\"SELECT 1 FROM pg_database WHERE datname = \'megaui\'\\");\n'
    "if (rowCount === 0) await admin.query('CREATE DATABASE megaui');\n"
    'await admin.end();\n'
    '})().catch((error) => { console.error(error); process.exit(1); });\n'
    '"\n'
    'exec node --import tsx /app/packages/database/src/migrate-locked.ts\n'
)


def _is_stock_website_db_init_script(script):
    if not isinstance(script, str) or "\r" in script or "#" in script:
        return False
    lines = tuple(ln.strip(" ") for ln in script.split("\n") if ln.strip(" "))
    return lines == _WEBSITE_DB_INIT_STOCK_LINES


def _megaui_effective_workdir(svc_cfg=None, info=None, *, wdir_override=None):
    """Return normalized effective working directory for Compose `svc_cfg` or inspect `info`, defaulting to `/app`."""
    raw = wdir_override
    if not raw and isinstance(svc_cfg, dict):
        raw = svc_cfg.get("working_dir")
    if not raw and isinstance(info, dict):
        cfg = info.get("Config")
        if isinstance(cfg, dict):
            raw = cfg.get("WorkingDir")
    s = str(raw or "").strip()
    return posixpath.normpath(s) if s else "/app"


def _expand_megaui_bin_candidates(raw_bin, eff_wdir, env_map):
    if not isinstance(raw_bin, str) or not raw_bin.strip():
        return []
    tok = raw_bin.strip()
    if "/" in tok:
        return [posixpath.normpath(tok) if tok.startswith("/") else posixpath.normpath(posixpath.join(eff_wdir, tok))]
    cands = []
    for std_dir in ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"):
        cands.append(posixpath.normpath(posixpath.join(std_dir, tok)))
    if isinstance(env_map, dict) and env_map.get("PATH"):
        for pdir in str(env_map["PATH"]).split(":"):
            resolved_pdir = (
                eff_wdir
                if not pdir
                else (posixpath.normpath(pdir) if pdir.startswith("/") else posixpath.normpath(posixpath.join(eff_wdir, pdir)))
            )
            cands.append(posixpath.normpath(posixpath.join(resolved_pdir, tok)))
    if tok in ("next", "prisma", "drizzle-kit"):
        cands.append(posixpath.normpath(posixpath.join("/app", "node_modules/.bin", tok)))
        cands.append(posixpath.normpath(posixpath.join(eff_wdir, "node_modules/.bin", tok)))
    return cands


def _collect_compose_mount_targets(svc_cfg=None, info=None):
    """Collect normalized container mount destinations from Compose config or `docker inspect` metadata."""
    targets = []
    if isinstance(svc_cfg, dict):
        vf = svc_cfg.get("volumes_from")
        if (isinstance(vf, (list, tuple)) and len(vf) > 0) or (isinstance(vf, str) and vf.strip()):
            return True, targets
        for vol in svc_cfg.get("volumes") or []:
            if isinstance(vol, dict) and isinstance(vol.get("target"), str) and vol["target"].strip():
                targets.append(vol["target"].strip())
            elif isinstance(vol, str):
                if ":" in vol:
                    parts = vol.split(":")
                    if len(parts) >= 2 and parts[0].strip() and parts[1].strip():
                        targets.append(parts[1].strip())
                elif vol.strip().startswith("/"):
                    targets.append(vol.strip())
        for cfg in svc_cfg.get("configs") or []:
            if isinstance(cfg, dict):
                raw_tgt = cfg.get("target")
                if isinstance(raw_tgt, str) and raw_tgt.strip():
                    t = raw_tgt.strip()
                    targets.append(t if t.startswith("/") else f"/{t}")
                elif cfg.get("source"):
                    targets.append(f"/{cfg['source']}")
            elif isinstance(cfg, str) and cfg.strip():
                s = cfg.strip()
                targets.append(s if s.startswith("/") else f"/{s}")
        for sec in svc_cfg.get("secrets") or []:
            if isinstance(sec, dict):
                raw_tgt = sec.get("target")
                if isinstance(raw_tgt, str) and raw_tgt.strip():
                    t = raw_tgt.strip()
                    targets.append(t if t.startswith("/") else posixpath.join("/run/secrets", t))
                elif sec.get("source"):
                    targets.append(posixpath.join("/run/secrets", str(sec["source"]).strip()))
            elif isinstance(sec, str) and sec.strip():
                targets.append(posixpath.join("/run/secrets", sec.strip()))
        raw_tmpfs = svc_cfg.get("tmpfs")
        if isinstance(raw_tmpfs, str):
            raw_tmpfs = [raw_tmpfs]
        if isinstance(raw_tmpfs, (list, tuple)):
            for item in raw_tmpfs:
                if isinstance(item, str) and item.strip():
                    targets.append(item.split(":", 1)[0].strip())
    if isinstance(info, dict):
        for m in info.get("Mounts") or []:
            if isinstance(m, dict) and isinstance(m.get("Destination"), str) and m["Destination"].strip():
                targets.append(m["Destination"].strip())
    return False, targets


def _megaui_mounts_replace_runtime(svc_cfg=None, info=None, *, script_rel=None, working_dir=None, extra_paths=None, env_map=None):
    """Return True if declared Compose `volumes`/`configs`/`secrets`/`tmpfs`/`volumes_from` or inspect `Mounts` shadow/replace shipped MegaUI runtime entrypoints or scripts."""
    has_vf, targets = _collect_compose_mount_targets(svc_cfg=svc_cfg, info=info)
    if has_vf:
        return True
    if not targets:
        return False
    eff_wdir = _megaui_effective_workdir(svc_cfg=svc_cfg, info=info, wdir_override=working_dir)
    protected = list(_MEGAUI_PROTECTED_RUNTIME_PATHS)
    if script_rel:
        norm_s = posixpath.normpath(script_rel)
        protected.append(norm_s)
        if not norm_s.startswith("/"):
            protected.append(posixpath.normpath(posixpath.join(eff_wdir, norm_s)))
    else:
        for rel_default in ("server.js", "apps/web/server.js", "apps/collab-server", "packages", "docker-entrypoint.sh"):
            protected.append(posixpath.normpath(posixpath.join(eff_wdir, rel_default)))
    if extra_paths:
        for raw_bin in extra_paths:
            protected.extend(_expand_megaui_bin_candidates(raw_bin, eff_wdir, env_map))
    prefix_trees = list(_MEGAUI_PROTECTED_PREFIX_TREES) + [
        posixpath.normpath(posixpath.join(eff_wdir, "apps/collab-server")),
        posixpath.normpath(posixpath.join(eff_wdir, "packages")),
    ]
    for raw_t in targets:
        dst = posixpath.normpath(raw_t)
        if dst == "/":
            return True
        for tree in prefix_trees:
            t_norm = posixpath.normpath(tree)
            if dst == t_norm or dst.startswith(t_norm + "/"):
                return True
        for prot in protected:
            p = posixpath.normpath(prot)
            if p == dst or p.startswith(dst.rstrip("/") + "/"):
                return True
    return False


def _mega2_mounts_replace_runtime(argv, *, svc_cfg=None, info=None):
    """Return True if mounts/configs/secrets/tmpfs/volumes_from shadow or replace resolved `mega2` binaries or wrappers."""
    has_vf, targets = _collect_compose_mount_targets(svc_cfg=svc_cfg, info=info)
    if has_vf:
        return True
    if not targets:
        return False
    raw_wdir = (
        svc_cfg.get("working_dir")
        if isinstance(svc_cfg, dict) and svc_cfg.get("working_dir")
        else ((info.get("Config") or {}).get("WorkingDir") if isinstance(info, dict) else None)
    )
    wdir_str = str(raw_wdir or "").strip()
    eff_wdir = posixpath.normpath(wdir_str) if wdir_str.startswith("/") else "/"
    raw_env = svc_cfg.get("environment") if isinstance(svc_cfg, dict) else (info.get("Config") or {}).get("Env")
    eff_env = _env_as_dict(raw_env)

    protected = []
    if isinstance(svc_cfg, dict) and svc_cfg.get("entrypoint") is None:
        protected.append("/usr/local/bin/mega2")
    elif isinstance(info, dict) and not (info.get("Config") or {}).get("Entrypoint"):
        protected.append("/usr/local/bin/mega2")

    idx = 0
    argv_list = list(argv or ())
    while idx < len(argv_list):
        base = posixpath.basename(argv_list[idx])
        if base in _MEGA2_INIT_WRAPPER_BINS:
            protected.extend(_expand_megaui_bin_candidates(argv_list[idx], eff_wdir, eff_env))
            idx += 1
            while idx < len(argv_list):
                wtok = argv_list[idx]
                if wtok == "--":
                    idx += 1
                    break
                if wtok in ("-e", "-p", "-r", "--rewrite"):
                    idx += 2
                    continue
                if wtok.startswith("-"):
                    idx += 1
                    continue
                break
            continue
        if base == "env":
            protected.extend(_expand_megaui_bin_candidates(argv_list[idx], eff_wdir, eff_env))
            idx += 1
            while idx < len(argv_list):
                tok = argv_list[idx]
                if tok == "--":
                    idx += 1
                    while idx < len(argv_list_items := argv_list) and "=" in argv_list_items[idx] and not argv_list_items[idx].startswith("="):
                        k, v = argv_list_items[idx].split("=", 1)
                        eff_env[k] = v
                        idx += 1
                    break
                if tok.startswith("-"):
                    consumed_next, is_split_string, actions = _parse_env_option_token(
                        tok, argv_list[idx + 1] if idx + 1 < len(argv_list) else None
                    )
                    if is_split_string or (tok != "-" and not actions):
                        return True
                    for act, val in actions:
                        if act == "clear":
                            eff_env.clear()
                        elif act == "u":
                            if not val:
                                return True
                            eff_env.pop(val, None)
                        elif act == "C":
                            if not val:
                                return True
                            eff_wdir = (
                                posixpath.normpath(val)
                                if val.startswith("/")
                                else posixpath.normpath(posixpath.join(eff_wdir, val))
                            )
                    idx += 2 if consumed_next else 1
                    continue
                if "=" in tok and not tok.startswith("="):
                    k, v = tok.split("=", 1)
                    eff_env[k] = v
                    idx += 1
                    continue
                break
            continue
        break

    if (
        idx < len(argv_list)
        and argv_list[idx] not in ("service", "--")
        and not argv_list[idx].startswith("-")
        and posixpath.basename(argv_list[idx]) in ("mega2", "mega")
    ):
        protected.extend(_expand_megaui_bin_candidates(argv_list[idx], eff_wdir, eff_env))
    else:
        protected.append("/usr/local/bin/mega2")

    for raw_t in targets:
        dst = posixpath.normpath(raw_t)
        if dst == "/":
            return True
        for prot in protected:
            p = posixpath.normpath(prot)
            if p == dst or p.startswith(dst.rstrip("/") + "/"):
                return True
    return False


def _resolve_megaui_host_endpoint(svc_name, env_map, *, raise_on_invalid, redact_values=False, next_cli=False):
    """Resolve effective `(host_ip, port)` for a host-network MegaUI service from `env_map`."""
    if next_cli:
        port_key = "PORT"
        host_ip = "0.0.0.0"
        raw_port = str(env_map.get(port_key) or "").strip()
        if not raw_port:
            if raise_on_invalid:
                msg = (
                    f"Missing {port_key} for host-network {svc_name!r} Next.js CLI launch."
                    if redact_values
                    else f"Missing non-empty {port_key} for host-network {svc_name!r} Next.js CLI launch."
                )
                raise ConfigError("INVALID_CONFIG", msg, key=f"compose.{svc_name}")
            return None
    else:
        if svc_name == "megaui-collab":
            bind_key, port_key = "MEGA_COLLAB_BIND", "MEGA_COLLAB_PORT"
            default_ip, default_port = "127.0.0.1", "7002"
        else:
            bind_key, port_key = "HOSTNAME", "PORT"
            default_ip, default_port = "0.0.0.0", "7001"
        raw_bind = env_map.get(bind_key)
        host_ip = default_ip if not raw_bind else _normalize_ipv4_host_ip(raw_bind)
        if host_ip is None:
            if raise_on_invalid:
                msg = (
                    f"Invalid {bind_key} bind address override in host-network service {svc_name!r}."
                    if redact_values
                    else f"Unresolvable non-IPv4 {bind_key} {raw_bind!r} in host-network service {svc_name!r}."
                )
                raise ConfigError("INVALID_CONFIG", msg, key=f"compose.{svc_name}")
            return None
        raw_port = str(env_map.get(port_key) or default_port).strip()
    if raise_on_invalid:
        try:
            p_lo, _ = _parse_port_range(raw_port, field_name=port_key, service=svc_name, allow_range=False)
        except ConfigError as exc:
            if redact_values:
                raise ConfigError(
                    "INVALID_CONFIG",
                    f"Invalid {port_key} override in host-network service {svc_name!r}.",
                    key=f"compose.{svc_name}",
                ) from exc
            raise
        return (host_ip, p_lo)
    if raw_port.isdecimal() and 1 <= int(raw_port) <= 65535:
        return (host_ip, int(raw_port))
    return None


_UNSAFE_NODE_OPTION_FLAGS = frozenset(
    (
        "--inspect",
        "--inspect-brk",
        "--inspect-wait",
        "--inspect-port",
        "--debug",
        "--debug-brk",
        "--debug-port",
        "--require",
        "--import",
        "--loader",
        "--experimental-loader",
        "--env-file",
        "--env-file-if-exists",
    )
)


def _has_unsafe_node_options(env_map):
    raw = str((env_map or {}).get("NODE_OPTIONS") or "").strip()
    if not raw:
        return False
    try:
        tokens = shlex.split(raw, posix=True)
    except ValueError:
        return True
    for tok in tokens:
        if tok.startswith("--"):
            opt = tok.split("=", 1)[0].replace("_", "-")
            if opt in _UNSAFE_NODE_OPTION_FLAGS:
                return True
        elif tok == "-r" or tok.startswith("-r"):
            return True
    return False


def _resolve_megaui_host_invocation(
    svc_name, base_env, raw_cmd, raw_ep, *, argv_override=None, svc_cfg=None, info=None, return_override_flags=False
):
    """Classify a host-network MegaUI invocation as `server`, `non_listening`, or `unresolved`, returning `(kind, eff_env, overrides_listener_env)`."""
    eff_env = dict(base_env or {})
    port_key, bind_key = ("MEGA_COLLAB_PORT", "MEGA_COLLAB_BIND") if svc_name == "megaui-collab" else ("PORT", "HOSTNAME")
    listener_keys = (port_key, bind_key)
    overrides_listener_env = False
    overrides_port_env = False
    overrides_bind_env = False

    def _ret(kind_val):
        if return_override_flags:
            return (kind_val, eff_env, overrides_listener_env, overrides_port_env, overrides_bind_env)
        return (kind_val, eff_env, overrides_listener_env)

    eff_wdir = _megaui_effective_workdir(svc_cfg=svc_cfg, info=info)
    if argv_override is None and raw_cmd is None and raw_ep is None:
        if eff_wdir not in _MEGAUI_SAFE_WORKDIRS:
            return _ret("unresolved")
        if _has_unsafe_node_options(eff_env):
            return _ret("unresolved")
        if port_key in eff_env and not str(eff_env.get(port_key) or "").strip():
            return _ret("unresolved")
        default_bins = (
            ("docker-entrypoint.sh", "pnpm", "node", "nodejs", "collab", "megaui-collab", *_MEGA2_INIT_WRAPPER_BINS, "env")
            if svc_name == "megaui-collab"
            else (
                ("docker-entrypoint.sh", "sh", "node", "nodejs", "pnpm", "drizzle-kit", *_MEGA2_INIT_WRAPPER_BINS, "env")
                if svc_name == "website-db-init"
                else ("docker-entrypoint.sh", "node", "nodejs", "next", "pnpm", *_MEGA2_INIT_WRAPPER_BINS, "env")
            )
        )
        if _megaui_mounts_replace_runtime(
            svc_cfg=svc_cfg, info=info, working_dir=eff_wdir, extra_paths=default_bins, env_map=eff_env
        ):
            return _ret("unresolved")
        return _ret("non_listening" if svc_name == "website-db-init" else "server")
    if argv_override is None:
        try:
            argv = _effective_mega2_argv(raw_cmd, raw_ep)
        except ConfigError:
            return _ret("unresolved")
    else:
        argv = list(argv_override)
    if not argv:
        return _ret("unresolved")
    idx = 0
    cleared_or_unset_port = False
    wrapper_keys = set()
    used_bins = []
    while idx < len(argv):
        base = posixpath.basename(argv[idx])
        if (
            base == "docker-entrypoint.sh"
            and idx + 1 < len(argv)
            and posixpath.basename(argv[idx + 1]) in (*_MEGA2_INIT_WRAPPER_BINS, "env")
        ):
            used_bins.extend(_expand_megaui_bin_candidates(argv[idx], eff_wdir, eff_env))
            idx += 1
            continue
        if base in _MEGA2_INIT_WRAPPER_BINS:
            used_bins.extend(_expand_megaui_bin_candidates(argv[idx], eff_wdir, eff_env))
            idx += 1
            while idx < len(argv):
                tok = argv[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-e", "-p", "-r", "--rewrite"):
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                break
            continue
        if base == "env":
            used_bins.extend(_expand_megaui_bin_candidates(argv[idx], eff_wdir, eff_env))
            idx += 1
            while idx < len(argv):
                tok = argv[idx]
                if tok == "--":
                    idx += 1
                    while idx < len(argv) and "=" in argv[idx] and not argv[idx].startswith("="):
                        k, v = argv[idx].split("=", 1)
                        eff_env[k] = v
                        wrapper_keys.add(k)
                        if k in listener_keys:
                            overrides_listener_env = True
                        if k == port_key:
                            overrides_port_env = True
                            cleared_or_unset_port = not v.strip()
                        if k == bind_key:
                            overrides_bind_env = True
                        idx += 1
                    break
                if tok.startswith("-"):
                    consumed_next, is_split_string, actions = _parse_env_option_token(
                        tok, argv[idx + 1] if idx + 1 < len(argv) else None
                    )
                    if is_split_string or (tok != "-" and not actions):
                        return _ret("unresolved")
                    for act, val in actions:
                        if act == "clear":
                            eff_env.clear()
                            overrides_listener_env = True
                            overrides_port_env = True
                            overrides_bind_env = True
                            cleared_or_unset_port = True
                        elif act == "u":
                            if not val:
                                return _ret("unresolved")
                            eff_env.pop(val, None)
                            if val in listener_keys:
                                overrides_listener_env = True
                            if val == port_key:
                                overrides_port_env = True
                                cleared_or_unset_port = True
                            if val == bind_key:
                                overrides_bind_env = True
                        elif act == "C":
                            if not val:
                                return _ret("unresolved")
                            eff_wdir = posixpath.normpath(val) if val.startswith("/") else posixpath.normpath(posixpath.join(eff_wdir, val))
                    idx += 2 if consumed_next else 1
                    continue
                if "=" in tok and not tok.startswith("="):
                    k, v = tok.split("=", 1)
                    eff_env[k] = v
                    wrapper_keys.add(k)
                    if k in listener_keys:
                        overrides_listener_env = True
                    if k == port_key:
                        overrides_port_env = True
                        cleared_or_unset_port = not v.strip()
                    if k == bind_key:
                        overrides_bind_env = True
                    idx += 1
                    continue
                break
            continue
        break
    tail = argv[idx:]
    if not tail:
        return _ret("unresolved")
    if len(tail) > 1 and posixpath.basename(tail[0]) == "docker-entrypoint.sh":
        used_bins.extend(_expand_megaui_bin_candidates(tail[0], eff_wdir, eff_env))
        tail = tail[1:]
    used_bins.extend(_expand_megaui_bin_candidates(tail[0], eff_wdir, eff_env))
    cmd_bin = posixpath.basename(tail[0])
    if cmd_bin in ("pnpm", "next"):
        used_bins.extend(_expand_megaui_bin_candidates("node", eff_wdir, eff_env))
    is_server = False
    is_next_cli = False
    is_non_listening = False
    script_rel = None
    if svc_name == "website-db-init":
        if cmd_bin == "sh" and len(tail) == 3 and tail[1] in ("-ec", "-c"):
            if eff_wdir in _MEGAUI_SAFE_WORKDIRS and _is_stock_website_db_init_script(tail[2]):
                for stock_bin in ("node", "pnpm", "drizzle-kit"):
                    used_bins.extend(_expand_megaui_bin_candidates(stock_bin, eff_wdir, eff_env))
                is_non_listening = True
            else:
                return _ret("unresolved")
        elif tuple(tail) == _WEBSITE_DB_INIT_KRD19_COMMAND and eff_wdir in _MEGAUI_SAFE_WORKDIRS:
            used_bins.extend(_expand_megaui_bin_candidates("tsx", eff_wdir, eff_env))
            is_non_listening = True
    if not is_non_listening and cmd_bin in ("node", "nodejs"):
        if (
            svc_name in ("megaui-next", "website-next")
            and len(tail) == 2
            and not tail[1].startswith("-")
            and posixpath.normpath(tail[1]) in _MEGAUI_NEXT_ENTRY_SCRIPTS
        ):
            is_server = True
            script_rel = tail[1]
        elif len(tail) == 2 and tail[1] in ("-v", "--version", "-h", "--help"):
            is_non_listening = True
        else:
            return _ret("unresolved")
    elif svc_name in ("megaui-next", "website-next") and tail == ["next", "start"]:
        is_server = True
        is_next_cli = True
    elif svc_name == "megaui-collab":
        if len(tail) == 1 and cmd_bin in ("megaui-collab", "collab"):
            is_server = True
        elif tail == ["pnpm", "--filter", "@megaui/collab-server", "start"]:
            is_server = True
        elif len(tail) == 2 and cmd_bin in ("megaui-collab", "collab") and tail[1] in ("-v", "-V", "--version", "-h", "--help"):
            is_non_listening = True
    if is_server:
        uses_relative_workdir = (
            (script_rel is not None and not str(script_rel).startswith("/"))
            or tail == ["next", "start"]
            or tail == ["pnpm", "--filter", "@megaui/collab-server", "start"]
        )
        if uses_relative_workdir and eff_wdir not in _MEGAUI_SAFE_WORKDIRS:
            return _ret("unresolved")
        if _has_unsafe_node_options(eff_env):
            return _ret("unresolved")
        if _megaui_mounts_replace_runtime(
            svc_cfg=svc_cfg, info=info, script_rel=script_rel, working_dir=eff_wdir, extra_paths=used_bins, env_map=eff_env
        ):
            return _ret("unresolved")
        if (cleared_or_unset_port or port_key in eff_env) and not str(eff_env.get(port_key) or "").strip():
            return _ret("unresolved")
        if is_next_cli and not str(eff_env.get("PORT") or "").strip():
            return _ret("unresolved")
        if (
            svc_name == "megaui-collab"
            and not str(eff_env.get("MEGA_COLLAB_PORT") or "").strip()
            and (cleared_or_unset_port or ("PORT" in wrapper_keys and bool(str(eff_env.get("PORT") or "").strip())))
        ):
            return _ret("unresolved")
        return _ret("server_next_cli" if is_next_cli else "server")
    if cmd_bin in ("true", "false"):
        is_non_listening = True
    elif not is_non_listening:
        tool_args = None
        if cmd_bin in ("prisma", "drizzle-kit"):
            tool_bin, tool_args = cmd_bin, tail[1:]
        elif cmd_bin in ("npx", "pnpm", "bunx") and len(tail) >= 2 and posixpath.basename(tail[1]) in ("prisma", "drizzle-kit"):
            used_bins.extend(_expand_megaui_bin_candidates(tail[1], eff_wdir, eff_env))
            tool_bin, tool_args = posixpath.basename(tail[1]), tail[2:]
        elif cmd_bin in ("pnpm", "npx", "bunx") and len(tail) >= 3 and tail[1] == "exec" and posixpath.basename(tail[2]) in ("prisma", "drizzle-kit"):
            used_bins.extend(_expand_megaui_bin_candidates("node", eff_wdir, eff_env))
            used_bins.extend(_expand_megaui_bin_candidates(tail[2], eff_wdir, eff_env))
            tool_bin, tool_args = posixpath.basename(tail[2]), tail[3:]
        else:
            tool_bin = ""
        if tool_args is not None:
            if tool_bin == "prisma" and tool_args:
                sub = tool_args[0]
                if sub in _MEGAUI_SAFE_PRISMA_SUBCOMMANDS:
                    is_non_listening = True
                elif sub == "db" and (len(tool_args) == 1 or tool_args[1] in _MEGAUI_SAFE_PRISMA_DB_SUBCOMMANDS):
                    is_non_listening = True
            elif tool_bin == "drizzle-kit" and tool_args and tool_args[0] in _MEGAUI_SAFE_DRIZZLE_SUBCOMMANDS:
                is_non_listening = True
            elif not tool_args:
                is_non_listening = True
    if is_non_listening:
        if eff_wdir not in _MEGAUI_SAFE_WORKDIRS:
            return _ret("unresolved")
        if cmd_bin not in ("true", "false") and _has_unsafe_node_options(eff_env):
            return _ret("unresolved")
        if _megaui_mounts_replace_runtime(
            svc_cfg=svc_cfg, info=info, script_rel=script_rel, working_dir=eff_wdir, extra_paths=used_bins, env_map=eff_env
        ):
            return _ret("unresolved")
        return _ret("non_listening")
    return _ret("unresolved")


def _find_unresolved_host_megaui_invocations(config):
    """Return structured safe metadata when host-network MegaUI or unrecognized services carry custom or unverified overrides."""
    if not isinstance(config, dict):
        return []
    services = config.get("services") or {}
    if not isinstance(services, dict):
        return []
    unresolved = []
    for svc_name in sorted(services):
        ui_cfg = services.get(svc_name)
        if not isinstance(ui_cfg, dict) or _compose_service_effective_replicas(ui_cfg, service_name=svc_name) == 0:
            continue
        eff_mode = _compose_service_effective_network_mode(services, svc_name)
        if eff_mode == "container":
            unresolved.append({"service": svc_name, "reason": "unresolved_container_network_mode"})
            continue
        if svc_name in ("mega2", "nginx") or eff_mode != "host":
            continue
        if svc_name not in ("megaui-next", "website-next", "megaui-collab", "website-db-init"):
            unresolved.append({"service": svc_name, "reason": "unrecognized_host_service"})
            continue
        kind, _, _ = _resolve_megaui_host_invocation(
            svc_name, _env_as_dict(ui_cfg.get("environment")), ui_cfg.get("command"), ui_cfg.get("entrypoint"), svc_cfg=ui_cfg
        )
        if kind == "unresolved":
            unresolved.append({"service": svc_name, "reason": "custom_command_override"})
    return unresolved


def _find_unresolved_host_mega2_invocations(config):
    """Return structured safe metadata for host-network `mega2` invocations whose TCP listeners cannot be resolved reliably."""
    if not isinstance(config, dict):
        return []
    services = config.get("services") or {}
    m2_cfg = services.get("mega2")
    if (
        not isinstance(m2_cfg, dict)
        or _compose_service_effective_replicas(m2_cfg, service_name="mega2") == 0
        or _compose_service_effective_network_mode(services, "mega2") != "host"
    ):
        return []
    argv = _effective_mega2_argv(m2_cfg.get("command"), m2_cfg.get("entrypoint"))
    if not argv:
        return [{"service": "mega2", "reason": "inherited_image_command"}]
    if _mega2_mounts_replace_runtime(argv, svc_cfg=m2_cfg):
        return [{"service": "mega2", "reason": "mounted_executable_override"}]
    bindings, declares_complete = _parse_mega2_service_cmd_with_meta(argv, strict=True)
    if not bindings and not declares_complete:
        return [{"service": "mega2", "reason": "unsupported_command"}]
    return []


def _collect_compose_nginx_mount_modes(svc_cfg):
    """Return `{normalized_container_dst: bool_is_read_only}` for mounts declared on Compose `nginx`."""
    ro_by_dst = {}
    for vol in svc_cfg.get("volumes") or []:
        if isinstance(vol, dict):
            dst = vol.get("target")
            if isinstance(dst, str) and dst.startswith("/"):
                ro_by_dst.setdefault(posixpath.normpath(dst), bool(vol.get("read_only")))
        elif isinstance(vol, str) and ":" in vol:
            parts = vol.split(":")
            if len(parts) >= 2 and parts[0] and parts[1].startswith("/"):
                opts = {tok.strip().lower() for tok in parts[2].split(",") if tok.strip()} if len(parts) >= 3 else set()
                ro_by_dst.setdefault(posixpath.normpath(parts[1]), "ro" in opts)
    return ro_by_dst


def _peel_nginx_wrapper_chain(argv, p_idx, base_env, base_wd):
    """Peel `_MEGA2_INIT_WRAPPER_BINS` and `env` wrappers, returning `(next_idx, eff_env, eff_wd, is_split_string)`."""
    cur_env = dict(base_env)
    cur_wd = base_wd
    limit = len(argv)
    while p_idx < limit:
        base = posixpath.basename(argv[p_idx])
        if base in _MEGA2_INIT_WRAPPER_BINS:
            p_idx += 1
            while p_idx < limit:
                wtok = argv[p_idx]
                if wtok == "--":
                    p_idx += 1
                    break
                if wtok in ("-e", "-p", "-r", "--rewrite"):
                    p_idx += 2
                    continue
                if wtok.startswith("-"):
                    p_idx += 1
                    continue
                break
            continue
        if base == "env":
            env_start_workdir = cur_wd
            p_idx += 1
            while p_idx < limit:
                etok = argv[p_idx]
                if etok == "--":
                    p_idx += 1
                    while p_idx < limit and "=" in argv[p_idx] and not argv[p_idx].startswith("="):
                        ek, ev = argv[p_idx].split("=", 1)
                        if ek:
                            cur_env[ek] = ev
                        p_idx += 1
                    break
                if etok.startswith("-"):
                    consumed_next, is_split_string, actions = _parse_env_option_token(
                        etok, argv[p_idx + 1] if p_idx + 1 < limit else None
                    )
                    if is_split_string:
                        return (p_idx, cur_env, cur_wd, True)
                    for act, val in actions:
                        if act == "clear":
                            cur_env.clear()
                        elif act == "u" and val is not None:
                            cur_env.pop(val, None)
                        elif act == "C" and val:
                            cur_wd = posixpath.normpath(
                                val if val.startswith("/") else posixpath.join(env_start_workdir, val)
                            )
                    p_idx += 2 if consumed_next else 1
                    continue
                if "=" in etok and not etok.startswith("="):
                    ek, ev = etok.split("=", 1)
                    if ek:
                        cur_env[ek] = ev
                    p_idx += 1
                    continue
                break
            continue
        break
    return (p_idx, cur_env, cur_wd, False)


def _nginx_entrypoint_hook_info(nx_cfg):
    """Return `(runs_hooks, entrypoint_script_path, eff_env, eff_wd)` for Compose `nginx` startup hooks."""
    cur_env = _env_as_dict(nx_cfg.get("environment"))
    raw_wd = str(nx_cfg.get("working_dir") or "/").strip()
    cur_wd = posixpath.normpath(raw_wd) if raw_wd.startswith("/") else "/"
    raw_ep = nx_cfg.get("entrypoint")
    if raw_ep is None:
        return (True, "/docker-entrypoint.sh", cur_env, cur_wd)
    eff_argv = _effective_mega2_argv(nx_cfg.get("command"), raw_ep)
    if not eff_argv:
        return (False, None, cur_env, cur_wd)
    next_pos, eff_env, eff_wd, is_split = _peel_nginx_wrapper_chain(eff_argv, 0, cur_env, cur_wd)
    if is_split:
        return (True, "/docker-entrypoint.sh", eff_env, eff_wd)
    if next_pos < len(eff_argv) and posixpath.basename(eff_argv[next_pos]) == "docker-entrypoint.sh":
        return (True, eff_argv[next_pos], eff_env, eff_wd)
    return (False, None, cur_env, cur_wd)


def _nginx_entrypoint_runs_hooks(nx_cfg):
    """Return True when Compose `nginx` uses the default or `docker-entrypoint.sh` entrypoint that executes startup hooks."""
    return _nginx_entrypoint_hook_info(nx_cfg)[0]


def _nginx_has_mounted_startup_hooks(nx_cfg, mounts_by_dst):
    """Return True when an entrypoint running startup hooks has `/docker-entrypoint.d` or `/docker-entrypoint.sh` mounted."""
    runs_hooks, ep_script, eff_env, eff_wd = _nginx_entrypoint_hook_info(nx_cfg)
    if not runs_hooks:
        return False
    for dst in mounts_by_dst:
        if dst == "/docker-entrypoint.d" or dst.startswith("/docker-entrypoint.d/"):
            return True
    tmpfs_targets = []
    raw_tmpfs = nx_cfg.get("tmpfs")
    if isinstance(raw_tmpfs, str):
        raw_tmpfs = [raw_tmpfs]
    if isinstance(raw_tmpfs, (list, tuple)):
        for item in raw_tmpfs:
            if isinstance(item, str) and item.strip():
                dst_part = item.split(":", 1)[0].strip()
                if dst_part.startswith("/"):
                    norm_t = posixpath.normpath(dst_part)
                    tmpfs_targets.append(norm_t)
                    if norm_t == "/docker-entrypoint.d" or norm_t.startswith("/docker-entrypoint.d/"):
                        return True
    owner = _nginx_owner_mount("/docker-entrypoint.d", mounts_by_dst)
    if owner is not None:
        owner_src = mounts_by_dst.get(owner)
        if owner == "/docker-entrypoint.d" or owner_src is None:
            return True
        rel = posixpath.relpath("/docker-entrypoint.d", owner)
        if os.path.lexists(os.path.join(owner_src, rel)):
            return True
    script_candidates = ["/docker-entrypoint.sh", "/usr/local/bin/docker-entrypoint.sh"]
    if ep_script:
        if ep_script.startswith("/"):
            cand_list = [posixpath.normpath(ep_script)]
        elif "/" in ep_script:
            cand_list = [posixpath.normpath(posixpath.join(eff_wd, ep_script))]
        else:
            path_dirs = ["/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"]
            raw_path = str(eff_env.get("PATH") or "")
            if raw_path:
                for seg in raw_path.split(":"):
                    resolved_seg = (
                        posixpath.normpath(seg)
                        if seg.startswith("/")
                        else posixpath.normpath(posixpath.join(eff_wd, seg or "."))
                    )
                    if resolved_seg not in path_dirs:
                        path_dirs.append(resolved_seg)
            cand_list = [posixpath.normpath(posixpath.join(pdir, ep_script)) for pdir in path_dirs]
            wd_cand = posixpath.normpath(posixpath.join(eff_wd, ep_script))
            if wd_cand not in cand_list:
                cand_list.append(wd_cand)
        for cand in cand_list:
            if cand not in script_candidates:
                script_candidates.append(cand)
    for sp in script_candidates:
        if sp in mounts_by_dst:
            return True
        for norm_t in tmpfs_targets:
            if norm_t == sp or norm_t == "/" or sp.startswith(norm_t.rstrip("/") + "/"):
                return True
        s_owner = _nginx_owner_mount(sp, mounts_by_dst)
        if s_owner is not None:
            s_src = mounts_by_dst.get(s_owner)
            if s_owner == sp or s_src is None:
                return True
            s_rel = posixpath.relpath(sp, s_owner)
            if os.path.lexists(os.path.join(s_src, s_rel)):
                return True
    return False


def _nginx_has_unmounted_envsubst_templates(nx_cfg, mounts_by_dst):
    """Return True when default/wrapper entrypoint envsubst templates can materialize into a non-read-only output dir."""
    env_map = _env_as_dict(nx_cfg.get("environment"))
    raw_wd = str(nx_cfg.get("working_dir") or "/").strip()
    workdir = posixpath.normpath(raw_wd) if raw_wd.startswith("/") else "/"
    ro_by_dst = _collect_compose_nginx_mount_modes(nx_cfg)

    def _resolve_nx_dir(raw_val, default_abs, cur_wd):
        text = str(raw_val if raw_val is not None else default_abs).strip()
        if not text:
            return default_abs
        return posixpath.normpath(text if text.startswith("/") else posixpath.join(cur_wd, text))

    def _check_envsubst_pair(cur_env, cur_wd):
        tpl_dir = _resolve_nx_dir(cur_env.get("NGINX_ENVSUBST_TEMPLATE_DIR"), "/etc/nginx/templates", cur_wd)
        out_dir = _resolve_nx_dir(cur_env.get("NGINX_ENVSUBST_OUTPUT_DIR"), "/etc/nginx/conf.d", cur_wd)
        tpl_prefix = "/" if tpl_dir == "/" else tpl_dir.rstrip("/") + "/"
        has_tpl_mount = any(
            dst.startswith(tpl_prefix) and (src is None or bool(src and os.path.lexists(src)))
            for dst, src in mounts_by_dst.items()
        )
        if not has_tpl_mount:
            tpl_owner = _nginx_owner_mount(tpl_dir, mounts_by_dst)
            if tpl_owner is not None:
                tpl_src = mounts_by_dst.get(tpl_owner)
                if tpl_owner == tpl_dir or tpl_src is None:
                    has_tpl_mount = True
                else:
                    rel = posixpath.relpath(tpl_dir, tpl_owner)
                    host_tpl = tpl_src if rel == "." else os.path.join(tpl_src, rel)
                    has_tpl_mount = os.path.lexists(host_tpl)
        if not has_tpl_mount:
            return False
        out_owner = _nginx_owner_mount(out_dir, mounts_by_dst)
        if out_owner is not None and ro_by_dst.get(out_owner, False) and mounts_by_dst.get(out_owner) is not None:
            out_host = mounts_by_dst.get(out_owner)
            if out_host and os.path.isdir(out_host):
                return False
        return True

    def _argv_runs_envsubst(argv, start_env, start_wd):
        pos = 0
        cur_env = dict(start_env)
        cur_wd = start_wd
        while pos < len(argv):
            next_pos, cur_env, cur_wd, is_split = _peel_nginx_wrapper_chain(argv, pos, cur_env, cur_wd)
            if is_split:
                return True
            if next_pos >= len(argv) or posixpath.basename(argv[next_pos]) != "docker-entrypoint.sh":
                break
            if _check_envsubst_pair(cur_env, cur_wd):
                return True
            pos = next_pos + 1
        return False

    raw_ep = nx_cfg.get("entrypoint")
    eff_argv = _effective_mega2_argv(nx_cfg.get("command"), raw_ep)
    if raw_ep is None:
        if _check_envsubst_pair(env_map, workdir):
            return True
        return _argv_runs_envsubst(eff_argv, env_map, workdir)
    if not eff_argv:
        return False
    return _argv_runs_envsubst(eff_argv, env_map, workdir)


_GATEWAY_ROLE_KEYS = ("ports.gateway_web", "ports.gateway_git", "ports.gateway_object", "ports.gateway_ssh")


def _role_matches_state(role_key, mode, scope, ssh_enabled):
    spec = schema.PORT_ROLES.get(role_key)
    if spec is None:
        return False
    return (
        mode in spec["modes"]
        and scope in spec["scopes"]
        and ((not spec["requires_ssh"]) or ssh_enabled)
    )


def _collect_compose_effective_bindings(
    config,
    state,
    schema_bindings,
    *,
    unresolved_host_nginx_out=None,
    claimed_bridge_sources_out=None,
):
    """Reconcile active schema bindings with bridge & host-network `config`, returning `(bindings, calibrated_ports, calibrated_bind_ip, unrepresentable_calibrated, unrepresentable_bind_ips, unpublished_bridge_roles)`."""
    active = [dict(b) for b in schema_bindings if b.get("active")]
    if config is None:
        return active, {}, None, {}, {}, {}

    values = state.get("values") or {}
    value_states = state.get("value_states") or {}
    mode = str(values.get("deployment.mode") or "storage-only")
    scope = str(values.get("access.scope") or "local")
    ssh_enabled = bool(values.get("ssh.enabled"))
    bind_ip_explicit = value_states.get("access.bind_ip") == "explicit"
    raw_services = config.get("services") or {}
    service_replicas = {
        svc: _compose_service_effective_replicas(cfg, service_name=svc)
        for svc, cfg in raw_services.items()
        if isinstance(cfg, dict)
    }
    active_services = {
        svc: cfg
        for svc, cfg in raw_services.items()
        if service_replicas.get(svc, 0) > 0
    }
    present_services = set(active_services.keys())
    multi_replica_shared = set()
    multi_replica_conflict_keys = set()

    calibrated_ports = {}
    unrepresentable_calibrated = {}
    unrepresentable_bind_ips = {}
    unpublished_bridge_roles = {}
    dropped_keys = set()
    calibrated_bind_ips = set()
    schema_bridge_endpoints = set()
    claimed_bridge_sources = claimed_bridge_sources_out if claimed_bridge_sources_out is not None else {}
    extra_bindings = []
    seen_endpoints = set()
    used_keys = {b["key"] for b in active}
    web_service = _resolve_web_override_service(raw_services)
    active_by_service = {}
    for b in active:
        if b["service"] == "megaui-next":
            b["service"] = web_service
        active_by_service.setdefault(b["service"], []).append(b)
    active_by_key = {b["key"]: b for b in active}
    claimed_schema_roles = set()

    for svc_name in sorted(active_services):
        svc_cfg = active_services[svc_name]
        if _compose_service_effective_network_mode(active_services, svc_name) == "host":
            host_bindings, host_declares_roles = _extract_compose_host_service_bindings_with_meta(
                svc_name, svc_cfg, top_configs=config.get("configs")
            )
            if svc_name == "nginx" and not host_declares_roles and unresolved_host_nginx_out is not None:
                unresolved_host_nginx_out.append({"service": "nginx", "reason": "unmounted_image_config"})
            declared_host_keys = {rk for rk, _, _, _ in host_bindings}
            for role_key, role_name, cfg_ip, cfg_port in host_bindings:
                existing = None if role_key in claimed_schema_roles else active_by_key.get(role_key)
                if existing is not None:
                    claimed_schema_roles.add(role_key)
                    dropped_keys.discard(role_key)
                    unpublished_bridge_roles.pop(role_key, None)
                    if (cfg_ip, cfg_port) != (existing["bind_ip"], int(existing["host_port"])):
                        if role_key in _GATEWAY_ROLE_KEYS and cfg_ip != existing["bind_ip"] and bind_ip_explicit:
                            raise ConfigError(
                                "PORT_CONFLICT",
                                f"Explicit access.bind_ip ({existing['bind_ip']}) contradicts host-network Compose service {svc_name!r} ({cfg_ip}:{cfg_port}).",
                                key="access.bind_ip",
                            )
                        if existing.get("explicit"):
                            raise ConfigError(
                                "PORT_CONFLICT",
                                f"Explicit {role_key} ({existing['bind_ip']}:{existing['host_port']}) contradicts host-network Compose service {svc_name!r} ({cfg_ip}:{cfg_port}).",
                                key=role_key,
                            )
                        if role_key in _GATEWAY_ROLE_KEYS:
                            if cfg_ip != existing["bind_ip"]:
                                calibrated_bind_ips.add(cfg_ip)
                        elif cfg_ip != "127.0.0.1":
                            unrepresentable_bind_ips[role_key] = cfg_ip
                        existing["bind_ip"] = cfg_ip
                        existing["host_port"] = cfg_port
                        existing["container_port"] = cfg_port
                        if role_key in schema.PORT_ROLE_KEYS:
                            if 1024 <= cfg_port <= 65535:
                                calibrated_ports[role_key] = cfg_port
                            elif 1 <= cfg_port < 1024:
                                unrepresentable_calibrated[role_key] = cfg_port
                    existing["service"] = svc_name
                    existing["transport"] = "host"
                    continue
                if svc_name == "nginx" and role_key not in schema.PORT_ROLE_KEYS:
                    matched_schema = next(
                        (
                            b for b in active_by_service.get("nginx", ())
                            if b["key"] not in claimed_schema_roles
                            and (b["bind_ip"], int(b["host_port"])) == (cfg_ip, cfg_port)
                        ),
                        None,
                    )
                    if matched_schema is not None:
                        claimed_schema_roles.add(matched_schema["key"])
                        dropped_keys.discard(matched_schema["key"])
                        unpublished_bridge_roles.pop(matched_schema["key"], None)
                        matched_schema["transport"] = "host"
                        continue
                if role_key in schema.PORT_ROLE_KEYS and role_key not in used_keys and _role_matches_state(role_key, mode, scope, ssh_enabled):
                    key_name = role_key
                else:
                    base_host_key = f"compose.{svc_name}.port.{cfg_port}"
                    key_name = base_host_key if base_host_key not in used_keys else f"compose.{svc_name}.{cfg_ip}.port.{cfg_port}"
                    role_name = f"compose_{svc_name}"
                used_keys.add(key_name)
                if key_name in schema.PORT_ROLE_KEYS and _role_matches_state(key_name, mode, scope, ssh_enabled):
                    if cfg_ip != "127.0.0.1":
                        unrepresentable_bind_ips[key_name] = cfg_ip
                    if 1024 <= cfg_port <= 65535:
                        calibrated_ports[key_name] = cfg_port
                    elif 1 <= cfg_port < 1024:
                        unrepresentable_calibrated[key_name] = cfg_port
                extra_bindings.append(
                    {
                        "key": key_name,
                        "role": role_name,
                        "service": svc_name,
                        "protocol": "tcp",
                        "bind_ip": cfg_ip,
                        "host_port": cfg_port,
                        "container_port": cfg_port,
                        "transport": "host",
                        "active": True,
                        "explicit": False,
                        "ssh_role": None,
                    }
                )
            if host_declares_roles:
                for b in active_by_service.get(svc_name, ()):
                    if b["key"] not in declared_host_keys and b["key"] not in claimed_schema_roles:
                        if svc_name == "nginx" and b.get("explicit"):
                            continue
                        dropped_keys.add(b["key"])
                        unpublished_bridge_roles[b["key"]] = svc_name
            continue

        # Expand all bridge TCP publications first so target remappings calibrate non-explicit schema roles.
        svc_pubs = []
        pubs_by_target = {}
        pub_source_meta = {}
        for entry_idx, (raw_host_ip, pub_str, tgt, proto, _) in enumerate(_normalize_port_entries(svc_cfg.get("ports"), service=svc_name)):
            if not pub_str or proto != "tcp":
                continue
            if raw_host_ip == "":
                bind_ip = "0.0.0.0"
            else:
                bind_ip = _normalize_ipv4_host_ip(raw_host_ip)
                if bind_ip is None:
                    raise ConfigError(
                        "INVALID_CONFIG",
                        f"Unresolvable non-IPv4 host_ip {raw_host_ip!r} in service {svc_name!r} port publication.",
                        key=f"compose.{svc_name}",
                    )
            pub_lo, pub_hi = _parse_port_range(pub_str, field_name="published", service=svc_name, allow_range=True)
            if (pub_hi - pub_lo) >= 64:
                raise ConfigError(
                    "INVALID_CONFIG",
                    f"Port range {pub_str!r} in service {svc_name!r} exceeds maximum probe span.",
                    key=f"compose.{svc_name}",
                )
            tgt_lo, tgt_hi = _parse_port_range(tgt, field_name="target", service=svc_name, allow_range=True)
            if (tgt_hi - tgt_lo) not in (0, pub_hi - pub_lo):
                raise ConfigError(
                    "INVALID_CONFIG",
                    f"Incompatible port range mapping {pub_str!r}:{tgt!r} in service {svc_name!r}.",
                    key=f"compose.{svc_name}",
                )
            replicas = service_replicas.get(svc_name, 1)
            shares_fixed_endpoint = replicas > 1 and (tgt_hi > tgt_lo or (pub_hi - pub_lo + 1) < replicas)
            for idx, host_port in enumerate(range(pub_lo, pub_hi + 1)):
                tgt_port = tgt_lo + idx if tgt_hi > tgt_lo else tgt_lo
                endpoint = (svc_name, "tcp", tgt_port, bind_ip, host_port)
                if shares_fixed_endpoint:
                    multi_replica_shared.add(endpoint)
                if endpoint in seen_endpoints:
                    continue
                seen_endpoints.add(endpoint)
                svc_pubs.append((tgt_port, bind_ip, host_port))
                pubs_by_target.setdefault(tgt_port, []).append((bind_ip, host_port))
                pub_source_meta[endpoint] = (entry_idx, pub_str)

        role_targets = _bridge_service_target_ports(svc_name, svc_cfg, ssh_enabled) if svc_name in active_by_service else {}
        if svc_name == "nginx" and svc_name in active_by_service:
            gw_labels = _labels_as_dict(svc_cfg.get("labels"))
            for lbl_key, rk in (
                ("ai.gitmega.web-port", "ports.gateway_web"),
                ("ai.gitmega.git-port", "ports.gateway_git"),
                ("ai.gitmega.object-port", "ports.gateway_object"),
                ("ai.gitmega.ssh-port", "ports.gateway_ssh"),
            ):
                raw_gp = str(gw_labels.get(lbl_key) or "").strip()
                if raw_gp:
                    gp_lo, _ = _parse_port_range(raw_gp, field_name=lbl_key, service=svc_name, allow_range=False)
                    role_targets[rk] = str(gp_lo)
        for b in active_by_service.get(svc_name, ()):
            if b["key"] in claimed_schema_roles:
                continue
            tgt_int = int(role_targets.get(b["key"], b["container_port"]))
            matching_pubs = pubs_by_target.get(tgt_int, [])
            available_pubs = [
                pair for pair in matching_pubs
                if (svc_name, "tcp", tgt_int, pair[0], pair[1]) not in schema_bridge_endpoints
            ]
            cur_pair = (b["bind_ip"], int(b["host_port"]))
            if not available_pubs:
                dropped_keys.add(b["key"])
                unpublished_bridge_roles[b["key"]] = svc_name
            elif b.get("explicit"):
                if cur_pair in available_pubs:
                    b["container_port"] = tgt_int
                    claimed_schema_roles.add(b["key"])
                    dropped_keys.discard(b["key"])
                    unpublished_bridge_roles.pop(b["key"], None)
                    claimed_ep = (svc_name, "tcp", tgt_int, b["bind_ip"], int(b["host_port"]))
                    schema_bridge_endpoints.add(claimed_ep)
                    src_idx, src_pub_str = pub_source_meta[claimed_ep]
                    claimed_bridge_sources[b["key"]] = {
                        "service": svc_name,
                        "bind_ip": b["bind_ip"],
                        "host_port": int(b["host_port"]),
                        "target": str(tgt_int),
                        "protocol": "tcp",
                        "published": src_pub_str,
                        "entry_index": src_idx,
                    }
                    if claimed_ep in multi_replica_shared:
                        multi_replica_conflict_keys.add(b["key"])
                else:
                    pub_desc = ", ".join(f"{ip}:{p}" for ip, p in available_pubs)
                    raise ConfigError(
                        "PORT_CONFLICT",
                        f"Explicit {b['key']} ({b['bind_ip']}:{b['host_port']}) contradicts bridge Compose service {svc_name!r} ({pub_desc}).",
                        key=b["key"],
                    )
            else:
                if b["key"] in _GATEWAY_ROLE_KEYS and bind_ip_explicit:
                    ip_matched = [pair for pair in available_pubs if pair[0] == b["bind_ip"]]
                    if not ip_matched:
                        raise ConfigError(
                            "PORT_CONFLICT",
                            f"Explicit access.bind_ip ({b['bind_ip']}) contradicts bridge Compose service {svc_name!r}.",
                            key="access.bind_ip",
                        )
                    cfg_ip, cfg_port = ip_matched[0]
                else:
                    cfg_ip, cfg_port = available_pubs[0]
                if (cfg_ip, cfg_port) == cur_pair:
                    b["container_port"] = tgt_int
                    claimed_schema_roles.add(b["key"])
                    dropped_keys.discard(b["key"])
                    unpublished_bridge_roles.pop(b["key"], None)
                    claimed_ep = (svc_name, "tcp", tgt_int, cfg_ip, cfg_port)
                    schema_bridge_endpoints.add(claimed_ep)
                    src_idx, src_pub_str = pub_source_meta[claimed_ep]
                    claimed_bridge_sources[b["key"]] = {
                        "service": svc_name,
                        "bind_ip": cfg_ip,
                        "host_port": int(cfg_port),
                        "target": str(tgt_int),
                        "protocol": "tcp",
                        "published": src_pub_str,
                        "entry_index": src_idx,
                    }
                    if claimed_ep in multi_replica_shared:
                        multi_replica_conflict_keys.add(b["key"])
                else:
                    if b["key"] in _GATEWAY_ROLE_KEYS:
                        if cfg_ip != b["bind_ip"]:
                            calibrated_bind_ips.add(cfg_ip)
                    elif cfg_ip != "127.0.0.1":
                        unrepresentable_bind_ips[b["key"]] = cfg_ip
                    b["bind_ip"] = cfg_ip
                    b["host_port"] = cfg_port
                    b["container_port"] = tgt_int
                    claimed_schema_roles.add(b["key"])
                    dropped_keys.discard(b["key"])
                    unpublished_bridge_roles.pop(b["key"], None)
                    claimed_ep = (svc_name, "tcp", tgt_int, cfg_ip, cfg_port)
                    schema_bridge_endpoints.add(claimed_ep)
                    src_idx, src_pub_str = pub_source_meta[claimed_ep]
                    claimed_bridge_sources[b["key"]] = {
                        "service": svc_name,
                        "bind_ip": cfg_ip,
                        "host_port": int(cfg_port),
                        "target": str(tgt_int),
                        "protocol": "tcp",
                        "published": src_pub_str,
                        "entry_index": src_idx,
                    }
                    if claimed_ep in multi_replica_shared:
                        multi_replica_conflict_keys.add(b["key"])
                    if b["key"] in schema.PORT_ROLE_KEYS:
                        if 1024 <= cfg_port <= 65535:
                            calibrated_ports[b["key"]] = cfg_port
                        elif 1 <= cfg_port < 1024:
                            unrepresentable_calibrated[b["key"]] = cfg_port

        for tgt_port, bind_ip, host_port in svc_pubs:
            endpoint = (svc_name, "tcp", tgt_port, bind_ip, host_port)
            if endpoint in schema_bridge_endpoints:
                continue
            if svc_name == "rustfs" and tgt_port == 9001 and "ports.rustfs_console" not in used_keys and _role_matches_state("ports.rustfs_console", mode, scope, ssh_enabled):
                key_name = "ports.rustfs_console"
                role_name = "rustfs_console"
            elif svc_name == "rustfs" and tgt_port == 9000 and "ports.rustfs_api" not in used_keys and _role_matches_state("ports.rustfs_api", mode, scope, ssh_enabled):
                key_name = "ports.rustfs_api"
                role_name = "rustfs_api"
            elif svc_name == "postgres" and tgt_port == 5432 and "ports.postgres" not in used_keys and _role_matches_state("ports.postgres", mode, scope, ssh_enabled):
                key_name = "ports.postgres"
                role_name = "postgres"
            elif svc_name == "redis" and tgt_port == 6379 and "ports.redis" not in used_keys and _role_matches_state("ports.redis", mode, scope, ssh_enabled):
                key_name = "ports.redis"
                role_name = "redis"
            else:
                base_key = f"compose.{svc_name}.port.{host_port}"
                key_name = base_key if base_key not in used_keys else f"compose.{svc_name}.{bind_ip}.port.{host_port}"
                role_name = f"compose_{svc_name}"
            used_keys.add(key_name)
            if endpoint in multi_replica_shared:
                multi_replica_conflict_keys.add(key_name)
            if key_name in schema.PORT_ROLE_KEYS and _role_matches_state(key_name, mode, scope, ssh_enabled):
                if bind_ip != "127.0.0.1":
                    unrepresentable_bind_ips[key_name] = bind_ip
                if 1024 <= host_port <= 65535:
                    calibrated_ports[key_name] = host_port
                elif 1 <= host_port < 1024:
                    unrepresentable_calibrated[key_name] = host_port
            extra_bindings.append(
                {
                    "key": key_name,
                    "role": role_name,
                    "service": svc_name,
                    "protocol": "tcp",
                    "bind_ip": bind_ip,
                    "host_port": host_port,
                    "container_port": tgt_port,
                    "transport": "published",
                    "active": True,
                    "explicit": False,
                    "ssh_role": None,
                }
            )

    for b in active:
        if b["key"] in dropped_keys or b["key"] in claimed_schema_roles:
            continue
        if b["service"] not in present_services:
            dropped_keys.add(b["key"])
            unpublished_bridge_roles[b["key"]] = b["service"]
    combined = [b for b in active if b["key"] not in dropped_keys] + extra_bindings
    # Fail closed if multiple local replicas claim the same fixed host endpoint or bindings overlap.
    overlap_conflicts = []
    for b in combined:
        replicas = service_replicas.get(b["service"], 1)
        if replicas > 1 and (
            b["transport"] in ("host", "host-network")
            or b["key"] in multi_replica_conflict_keys
            or (b["service"], "tcp", int(b["container_port"]), b["bind_ip"], int(b["host_port"])) in multi_replica_shared
        ):
            overlap_conflicts.append(
                {
                    "port": int(b["host_port"]),
                    "keys": [b["key"]],
                    "bind_ips": [b["bind_ip"]],
                    "service": b["service"],
                    "replicas": replicas,
                }
            )
    for i in range(len(combined)):
        for j in range(i + 1, len(combined)):
            a, b = combined[i], combined[j]
            if int(a["host_port"]) == int(b["host_port"]) and _host_ips_overlap(a["bind_ip"], b["bind_ip"]):
                overlap_conflicts.append(
                    {
                        "port": int(a["host_port"]),
                        "keys": [a["key"], b["key"]],
                        "bind_ips": sorted({a["bind_ip"], b["bind_ip"]}),
                    }
                )
    if overlap_conflicts:
        parts = [
            (
                f"{item['keys'][0]} across {item['replicas']} replicas of {item['service']!r} on port {item['port']} ({', '.join(item['bind_ips'])})"
                if "replicas" in item
                else f"{' vs '.join(item['keys'])} on port {item['port']} ({', '.join(item['bind_ips'])})"
            )
            for item in overlap_conflicts
        ]
        raise ConfigError(
            "PORT_CONFLICT",
            "Active port role conflict with Compose publication: " + "; ".join(parts) + ".",
            key=overlap_conflicts[0]["keys"][0],
            details={"conflicts": overlap_conflicts},
        )
    gw_bind_ips = {b["bind_ip"] for b in combined if b["key"] in _GATEWAY_ROLE_KEYS}
    if len(gw_bind_ips) > 1 or len(calibrated_bind_ips) > 1:
        calibrated_bind_ip = None
        disjoint = sorted(gw_bind_ips | calibrated_bind_ips)
        unrepresentable_bind_ips["access.bind_ip"] = ", ".join(disjoint)
    else:
        calibrated_bind_ip = next(iter(calibrated_bind_ips)) if len(calibrated_bind_ips) == 1 else None
    return combined, calibrated_ports, calibrated_bind_ip, unrepresentable_calibrated, unrepresentable_bind_ips, unpublished_bridge_roles


def _evaluate_tcp_binding_probe(binding, exempt_list, *, docker_bin="docker"):
    """Probe one active binding and classify it with live exemption and privileged-port inspection."""
    bind_ip = binding["bind_ip"]
    host_port = int(binding["host_port"])
    probe = probe_tcp_bind(bind_ip, host_port, min_port=1, key=binding["key"])
    record = {
        "key": binding["key"],
        "role": binding["role"],
        "service": binding["service"],
        "bind_ip": bind_ip,
        "port": host_port,
        "transport": binding["transport"],
        "available": probe["available"],
        "errno": probe["errno"],
        "reason": probe["reason"],
    }
    if probe["available"]:
        record["status"] = "available"
        return "available", record
    if probe["reason"] == "in_use":
        match, unverified_reason = _matching_exempt(bind_ip, host_port, exempt_list, docker_bin=docker_bin)
        if match is not None:
            record["status"] = "exempt_self"
            record["exempt_by"] = {
                "bind_ip": match["bind_ip"],
                "port": match["port"],
                "service": match["service"],
                "container": match["container"],
                "transport": match["transport"],
            }
            return "exempt", record
        if unverified_reason is not None:
            record["status"] = "exemption_unverified"
            record["detail"] = unverified_reason
            return "unverified", record
        record["status"] = "occupied"
        return "conflict", record
    if _is_unprivileged_low_port_eacces(host_port, probe):
        rows, linux_priv_indep_ok = _host_tcp_listener_records_with_meta(host_port)
        wildcard_occupied = False
        if rows is None:
            priv_indep_ok = False
            overlapping = None
        elif not sys.platform.startswith("linux"):
            ns_rows = _bsd_netstat_tcp_listeners(host_port)
            if ns_rows is None:
                priv_indep_ok = False
                overlapping = None
            else:
                rows = _merge_listener_records(rows, ns_rows)
                wildcard_probe = (
                    probe_tcp_bind("0.0.0.0", host_port, min_port=1, key=binding["key"])
                    if bind_ip != "0.0.0.0"
                    else probe
                )
                wildcard_occupied = wildcard_probe.get("reason") == "in_use"
                priv_indep_ok = bool(wildcard_probe.get("available"))
                overlapping = [r for r in rows if _host_ips_overlap(bind_ip, r["bind_ip"])]
        else:
            priv_indep_ok = linux_priv_indep_ok
            overlapping = [r for r in rows if _host_ips_overlap(bind_ip, r["bind_ip"])]
        match, unverified_reason = _matching_exempt(bind_ip, host_port, exempt_list, docker_bin=docker_bin)
        if overlapping or wildcard_occupied:
            if match is not None:
                record["status"] = "exempt_self"
                record["exempt_by"] = {
                    "bind_ip": match["bind_ip"],
                    "port": match["port"],
                    "service": match["service"],
                    "container": match["container"],
                    "transport": match["transport"],
                }
                return "exempt", record
            if unverified_reason is not None:
                record["status"] = "exemption_unverified"
                record["detail"] = unverified_reason
                return "unverified", record
            record["status"] = "occupied"
            record["reason"] = "in_use"
            return "conflict", record
        if match is not None:
            record["status"] = "exempt_self"
            record["exempt_by"] = {
                "bind_ip": match["bind_ip"],
                "port": match["port"],
                "service": match["service"],
                "container": match["container"],
                "transport": match["transport"],
            }
            return "exempt", record
        if unverified_reason is not None:
            record["status"] = "exemption_unverified"
            record["detail"] = unverified_reason
            return "unverified", record
        if priv_indep_ok:
            record["available"] = True
            record["status"] = "available"
            record["detail"] = "privileged port bind bypassed for non-root caller; privilege-independent listener scan clear"
            return "available", record
        record["status"] = "exemption_unverified"
        record["detail"] = f"cannot verify privileged port {bind_ip}:{host_port} availability without privilege-independent listener inspection"
        return "unverified", record
    record["status"] = probe["reason"]
    if "detail" in probe:
        record["detail"] = probe["detail"]
    return "hard_error", record


def _raise_for_probe_record(category, record, probes):
    """Raise the canonical fail-closed ConfigError for a non-available endpoint classification."""
    if category == "hard_error":
        if record["reason"] == "addr_not_avail":
            err_code = "BIND_ADDRESS_UNAVAILABLE"
        elif record["reason"] == "permission_denied":
            err_code = "PORT_BIND_PERMISSION_DENIED"
        else:
            err_code = "PORT_PROBE_FAILED"
        raise ConfigError(
            err_code,
            f"Host port probe failed: {record['key']} on {record['bind_ip']}:{record['port']} ({record['errno']}).",
            key=record["key"],
            details={"errors": [record], "probes": probes},
        )
    if category == "unverified":
        raise ConfigError(
            "PORT_EXEMPTION_CHECK_FAILED",
            f"Cannot verify host-network listener ownership: {record['key']} on {record['bind_ip']}:{record['port']} ({record['detail']}).",
            key=record["key"],
            details={"errors": [record], "probes": probes},
        )
    raise ConfigError(
        "PORT_IN_USE",
        f"Active host port conflict (port already in use by external listener): {record['key']} on {record['bind_ip']}:{record['port']} (service {record['service']}).",
        key=record["key"],
        details={"conflicts": [record], "probes": probes},
    )


def _raise_if_unrepresentable_for_apply(
    unrepresentable_calibrated,
    unrepresentable_bind_ips,
    applied_updates,
    probes,
    *,
    unpublished_bridge_roles=None,
):
    """Reject calibrated ports (<1024), non-schema bind IPs, or unpublished bridge TCP roles that cannot round-trip cleanly."""
    if unpublished_bridge_roles:
        first_k = next(iter(unpublished_bridge_roles))
        parts = [f"{k} (service {v})" for k, v in unpublished_bridge_roles.items()]
        raise ConfigError(
            "INVALID_VALUE",
            "Cannot represent absent, inactive, or unpublished Compose TCP role in installer port state for --apply-avoidance: " + "; ".join(parts) + ".",
            key=first_k,
            details={"unpublished_roles": unpublished_bridge_roles, "probes": probes},
        )
    if unrepresentable_bind_ips:
        first_k = next(iter(unrepresentable_bind_ips))
        parts = [f"{k}={v}" for k, v in unrepresentable_bind_ips.items()]
        raise ConfigError(
            "INVALID_VALUE",
            "Cannot represent calibrated Compose bind address in installer port state for --apply-avoidance: " + "; ".join(parts) + ".",
            key=first_k,
            details={"unrepresentable_bind_ips": unrepresentable_bind_ips, "probes": probes},
        )
    unresolved_low = {k: p for k, p in unrepresentable_calibrated.items() if k not in applied_updates}
    if unresolved_low:
        first_k = next(iter(unresolved_low))
        parts = [f"{k}={p}" for k, p in unresolved_low.items()]
        raise ConfigError(
            "INVALID_VALUE",
            "Cannot represent retained low TCP port (< 1024) in installer port state for --apply-avoidance: " + "; ".join(parts) + ".",
            key=first_k,
            details={"unrepresentable_ports": unresolved_low, "probes": probes},
        )


def probe_active_ports(
    state,
    *,
    config=None,
    exempt_bindings=None,
    project=None,
    authority_root=None,
    auto_avoid=False,
    apply_avoidance=False,
    provenance="cli",
    docker_bin="docker",
    schema_map=None,
    environ=None,
):
    """Probe all active host port bindings (including retained `config` publications), exempting live containers owned by `project`."""
    if config is not None:
        _validate_base_compose_config(config, active_only=True)
        reconciled = _reconcile_base_platform_and_mode(state, config, run_derive=False, active_only=True)
        if reconciled is not state:
            schema.derive_values(reconciled, schema=schema_map, environ=environ, validate_ports=False)
            state = reconciled
        schema_bindings = schema.resolve_port_bindings(state, schema=schema_map)
    else:
        schema_bindings = schema.validate_port_bindings(state, schema=schema_map)
    unresolved_host_nginx = []
    claimed_bridge_sources = {}
    effective_bindings, calibrated_ports, calibrated_bind_ip, unrepresentable_calibrated, unrepresentable_bind_ips, unpublished_bridge_roles = (
        _collect_compose_effective_bindings(
            config,
            state,
            schema_bindings,
            unresolved_host_nginx_out=unresolved_host_nginx,
            claimed_bridge_sources_out=claimed_bridge_sources,
        )
    )
    unresolved_host_invocations = _find_unresolved_host_mega2_invocations(config)
    unresolved_host_megaui = _find_unresolved_host_megaui_invocations(config)
    effective_state = copy.deepcopy(state)
    calibrated_url_report = {"recomputed": {}, "preserved_explicit": []}
    if (calibrated_ports or calibrated_bind_ip) and not unrepresentable_bind_ips:
        old_effective_host = schema._host(effective_state.get("values") or {})
        eff_vstates = effective_state.setdefault("value_states", {})
        eff_prov = effective_state.setdefault("provenance", {})
        if calibrated_bind_ip:
            effective_state["values"]["access.bind_ip"] = calibrated_bind_ip
            eff_vstates["access.bind_ip"] = "explicit"
            eff_prov["access.bind_ip"] = "saved"
        for cal_k, cal_p in calibrated_ports.items():
            effective_state["values"][cal_k] = int(cal_p)
            eff_vstates[cal_k] = "explicit"
            eff_prov[cal_k] = "saved"
        if not unrepresentable_calibrated and not unpublished_bridge_roles:
            schema.validate_port_bindings(effective_state, schema=schema_map)
        recompute_keys = list(calibrated_ports.keys())
        host_changed = bool(
            calibrated_bind_ip and schema._host(effective_state.get("values") or {}) != old_effective_host
        )
        if calibrated_bind_ip:
            active_keys = {b["key"] for b in effective_bindings}
            for gw_k in _GATEWAY_ROLE_KEYS:
                if gw_k in active_keys and gw_k not in recompute_keys:
                    recompute_keys.append(gw_k)
        if recompute_keys or host_changed:
            calibrated_url_report = schema.recompute_port_dependent_urls(
                effective_state,
                recompute_keys,
                include_host_urls=host_changed,
                schema=schema_map,
                environ=environ,
            )
    elif config is not None and not unrepresentable_calibrated and not unrepresentable_bind_ips and not unpublished_bridge_roles:
        schema.validate_port_bindings(effective_state, schema=schema_map)
    exempt_list = _normalize_exempt_bindings(exempt_bindings)
    if project:
        exempt_list.extend(
            discover_project_active_ports(
                project,
                authority_root=authority_root,
                docker_bin=docker_bin,
            )
        )

    probes = []
    conflicts = []
    exempt = []
    hard_errors = []
    unverified_errors = []

    for binding in effective_bindings:
        category, record = _evaluate_tcp_binding_probe(binding, exempt_list, docker_bin=docker_bin)
        probes.append(record)
        if category == "exempt":
            exempt.append(record)
        elif category == "conflict":
            conflicts.append(record)
        elif category == "unverified":
            unverified_errors.append(record)
        elif category == "hard_error":
            hard_errors.append(record)

    if hard_errors:
        first = hard_errors[0]
        if first["reason"] == "addr_not_avail":
            err_code = "BIND_ADDRESS_UNAVAILABLE"
        elif first["reason"] == "permission_denied":
            err_code = "PORT_BIND_PERMISSION_DENIED"
        else:
            err_code = "PORT_PROBE_FAILED"
        summary = "; ".join(
            f"{item['key']} on {item['bind_ip']}:{item['port']} ({item['errno']})"
            for item in hard_errors
        )
        raise ConfigError(
            err_code,
            f"Host port probe failed: {summary}.",
            key=first["key"],
            details={"errors": hard_errors, "probes": probes},
        )

    if unverified_errors:
        first = unverified_errors[0]
        summary = "; ".join(
            f"{item['key']} on {item['bind_ip']}:{item['port']} ({item['detail']})"
            for item in unverified_errors
        )
        raise ConfigError(
            "PORT_EXEMPTION_CHECK_FAILED",
            f"Cannot verify host-network listener ownership: {summary}.",
            key=first["key"],
            details={"errors": unverified_errors, "probes": probes},
        )

    def _verify_applied_state_endpoints(final_state, avoided_map=None):
        """Ensure every active role in returned installer state matches its probed/avoided (bind_ip, port) and is live-free."""
        probed_by_key = {item["key"]: (item["bind_ip"], int(item["port"]), item["status"]) for item in probes}
        verified_endpoints = {
            (item["key"], item["bind_ip"], int(item["port"]))
            for item in probes
            if item["status"] in ("available", "exempt_self")
        }
        avoided = {k: int(v) for k, v in (avoided_map or {}).items()}
        for b in schema.resolve_port_bindings(final_state, schema=schema_map):
            if not b["active"]:
                continue
            rk = b["key"]
            act_ip = b["bind_ip"]
            act_port = int(b["host_port"])
            if rk in probed_by_key:
                pr_ip, pr_port, _ = probed_by_key[rk]
                if act_ip != pr_ip:
                    raise ConfigError(
                        "INVALID_VALUE",
                        f"Applied state bind_ip {act_ip} for {rk} does not match probed bind_ip {pr_ip}.",
                        key=rk,
                        details={"expected_bind_ip": pr_ip, "actual_bind_ip": act_ip, "probes": probes},
                    )
                exp_port = avoided[rk] if rk in avoided else pr_port
                if act_port != exp_port:
                    raise ConfigError(
                        "PORT_CONFLICT",
                        f"Applied state port {rk}={act_ip}:{act_port} does not match expected {pr_ip}:{exp_port}.",
                        key=rk,
                    )
            if (rk, act_ip, act_port) not in verified_endpoints:
                cat, rec = _evaluate_tcp_binding_probe(b, exempt_list, docker_bin=docker_bin)
                if cat not in ("available", "exempt"):
                    _raise_for_probe_record(cat, rec, probes)
        if config is not None:
            m2_cfg = (config.get("services") or {}).get("mega2")
            if (
                isinstance(m2_cfg, dict)
                and _compose_service_effective_replicas(m2_cfg, service_name="mega2") > 0
                and m2_cfg.get("entrypoint") is not None
            ):
                ep_argv = _command_argv(m2_cfg.get("entrypoint"))
                base_cmd = _command_argv(m2_cfg.get("command"))
                eff_argv = ep_argv + base_cmd
                final_vals = final_state.get("values") or {}
                final_ssh = bool(final_vals.get("ssh.enabled"))
                final_bindings = [b for b in schema.resolve_port_bindings(final_state, schema=schema_map) if b["active"] and b["service"] == "mega2"]
                if _compose_service_effective_network_mode(config.get("services") or {}, "mega2") == "host":
                    http_b = next((b for b in final_bindings if b["key"] == "ports.mega2_http"), None)
                    ssh_b = next((b for b in final_bindings if b["key"] == "ports.mega2_ssh"), None)
                    if http_b is not None:
                        new_http = str(http_b["host_port"])
                        if final_ssh and ssh_b is not None:
                            desired_service_args = [
                                "service", "multi", "http", "ssh",
                                "--host", "127.0.0.1",
                                "-p", new_http,
                                "--ssh-port", str(ssh_b["host_port"]),
                            ]
                            expected_host_bindings = [
                                ("ports.mega2_http", "mega2_http", "127.0.0.1", int(new_http)),
                                ("ports.mega2_ssh", "mega2_ssh", "127.0.0.1", int(ssh_b["host_port"])),
                            ]
                        else:
                            desired_service_args = ["service", "http", "--host", "127.0.0.1", "-p", new_http]
                            expected_host_bindings = [("ports.mega2_http", "mega2_http", "127.0.0.1", int(new_http))]
                        cur_bindings, cur_complete = _parse_mega2_service_cmd_with_meta(eff_argv, strict=False)
                        if not (cur_complete and cur_bindings == expected_host_bindings):
                            new_cmd = _rewrite_mega2_command_for_entrypoint(ep_argv, base_cmd, desired_service_args)
                            merged_bindings, merged_complete = _parse_mega2_service_cmd_with_meta(ep_argv + new_cmd, strict=True)
                            if not merged_complete or merged_bindings != expected_host_bindings:
                                raise ConfigError(
                                    "INVALID_VALUE",
                                    "Applied mega2 command override does not match expected host-network listener endpoints.",
                                    key="ports.mega2_http",
                                )
                else:
                    role_targets = _bridge_service_target_ports("mega2", m2_cfg, final_ssh)
                    peeled_eff = eff_argv[_peel_init_wrapper_prefix(eff_argv) :]
                    base_host = _cmd_flag(peeled_eff, "--host") or "0.0.0.0"
                    base_http_port = role_targets["ports.mega2_http"]
                    base_ssh_port = role_targets["ports.mega2_ssh"]
                    cur_bindings, cur_complete = _parse_mega2_service_cmd_with_meta(eff_argv, strict=False)
                    cur_keys = {rk for rk, _, _, _ in cur_bindings}
                    if final_ssh:
                        already_matches = (
                            bool(ep_argv)
                            and cur_complete
                            and cur_keys == {"ports.mega2_http", "ports.mega2_ssh"}
                            and any(rk == "ports.mega2_http" and str(p) == base_http_port for rk, _, _, p in cur_bindings)
                            and any(rk == "ports.mega2_ssh" and str(p) == base_ssh_port for rk, _, _, p in cur_bindings)
                        )
                        if not already_matches:
                            new_cmd = _rewrite_mega2_command_for_entrypoint(
                                ep_argv,
                                base_cmd,
                                [
                                    "service", "multi", "http", "ssh",
                                    "--host", base_host,
                                    "-p", base_http_port,
                                    "--ssh-port", base_ssh_port,
                                ],
                            )
                            _parse_mega2_service_cmd_with_meta(ep_argv + new_cmd, strict=True)
                    elif "ports.mega2_ssh" in cur_keys or _cmd_flag(peeled_eff, "--ssh-port") is not None or ("ssh" in peeled_eff and not cur_complete):
                        new_cmd = _rewrite_mega2_command_for_entrypoint(
                            ep_argv,
                            base_cmd,
                            ["service", "http", "--host", base_host, "-p", base_http_port],
                        )
                        _parse_mega2_service_cmd_with_meta(ep_argv + new_cmd, strict=True)
            final_by_key = {b["key"]: b for b in schema.resolve_port_bindings(final_state, schema=schema_map) if b["active"]}
            applied_ovr = ports_override_model(final_state, config=config)
            for ui_svc in ("megaui-next", "website-next", "megaui-collab"):
                ui_cfg = (config.get("services") or {}).get(ui_svc)
                if (
                    not isinstance(ui_cfg, dict)
                    or _compose_service_effective_replicas(ui_cfg, service_name=ui_svc) == 0
                    or _compose_service_effective_network_mode(config.get("services") or {}, ui_svc) != "host"
                ):
                    continue
                patched_env = {
                    **_env_as_dict(ui_cfg.get("environment")),
                    **((applied_ovr.get("services") or {}).get(ui_svc, {}).get("environment") or {}),
                }
                kind, eff_env, _overrides_listener_env = _resolve_megaui_host_invocation(
                    ui_svc, patched_env, ui_cfg.get("command"), ui_cfg.get("entrypoint"), svc_cfg=ui_cfg
                )
                if kind in ("server", "server_next_cli"):
                    role_key = "ports.collab" if ui_svc == "megaui-collab" else "ports.web"
                    eff_ip, eff_port = _resolve_megaui_host_endpoint(
                        ui_svc,
                        eff_env,
                        raise_on_invalid=True,
                        redact_values=True,
                        next_cli=(kind == "server_next_cli"),
                    )
                    final_b = final_by_key.get(role_key)
                    if final_b is None or (final_b["bind_ip"], int(final_b["host_port"])) != (eff_ip, eff_port):
                        raise ConfigError(
                            "INVALID_VALUE",
                            f"Applied state {role_key} cannot update host-network {ui_svc!r} listener.",
                            key=role_key,
                        )

    def _raise_if_unresolved_host_invocations():
        if unresolved_host_invocations:
            raise ConfigError(
                "INVALID_CONFIG",
                "Cannot reliably resolve host-network 'mega2' TCP listeners from supplied Compose command/entrypoint.",
                key="compose.mega2",
                details={
                    "service": "mega2",
                    "reason": unresolved_host_invocations[0]["reason"],
                    "unresolved_invocations": unresolved_host_invocations,
                    "probes": probes,
                },
            )
        if unresolved_host_nginx:
            raise ConfigError(
                "INVALID_CONFIG",
                "Cannot reliably verify host-network 'nginx' TCP listeners because image-internal configuration is not fully mounted or overridden.",
                key="compose.nginx",
                details={
                    "service": "nginx",
                    "reason": unresolved_host_nginx[0]["reason"],
                    "unresolved_invocations": unresolved_host_nginx,
                    "probes": probes,
                },
            )
        if unresolved_host_megaui:
            first_ui = unresolved_host_megaui[0]
            msg = (
                f"Cannot reliably resolve network_mode container/service namespace join for {first_ui['service']!r}."
                if first_ui["reason"] == "unresolved_container_network_mode"
                else f"Cannot reliably resolve host-network {first_ui['service']!r} TCP listeners from supplied Compose command/entrypoint/runtime options."
            )
            raise ConfigError(
                "INVALID_CONFIG",
                msg,
                key=f"compose.{first_ui['service']}",
                details={
                    "service": first_ui["service"],
                    "reason": first_ui["reason"],
                    "unresolved_invocations": unresolved_host_megaui,
                    "probes": probes,
                },
            )

    if conflicts:
        if auto_avoid or apply_avoidance:
            if apply_avoidance:
                eff_vals = effective_state.get("values") or {}
                eff_mode = str(eff_vals.get("deployment.mode") or "storage-only")
                eff_scope = str(eff_vals.get("access.scope") or "local")
                eff_ssh = bool(eff_vals.get("ssh.enabled"))
                non_schema = [
                    c for c in conflicts
                    if c["key"] not in schema.PORT_ROLE_KEYS
                    or not _role_matches_state(c["key"], eff_mode, eff_scope, eff_ssh)
                ]
                if non_schema:
                    parts = [
                        f"{item['key']} on {item['bind_ip']}:{item['port']} (service {item['service']})"
                        for item in non_schema
                    ]
                    raise ConfigError(
                        "PORT_IN_USE",
                        "Cannot apply automatic port avoidance to non-schema Compose publication: " + "; ".join(parts) + ".",
                        key=non_schema[0]["key"],
                        details={"conflicts": non_schema, "probes": probes},
                    )
            reserved = [
                (item["bind_ip"], item["port"])
                for item in probes
                if item["status"] in ("available", "exempt_self")
            ]
            suggestions = {}
            for item in conflicts:
                sug = find_available_port(
                    item["bind_ip"],
                    max(int(item["port"]), 1024),
                    reserved_bindings=reserved,
                    key=item["key"],
                )
                item["suggested_port"] = sug
                suggestions[item["key"]] = sug
                reserved.append((item["bind_ip"], sug))
            if apply_avoidance:
                applied_updates = dict(suggestions)
                if "ports.gateway_ssh" in applied_updates and "ports.mega2_ssh" not in applied_updates:
                    m2_probe = next((item for item in probes if item["key"] == "ports.mega2_ssh"), None)
                    if (
                        m2_probe is not None
                        and effective_state.get("value_states", {}).get("ports.mega2_ssh") != "explicit"
                    ):
                        new_gw_ssh = int(applied_updates["ports.gateway_ssh"])
                        cur_m2_ssh = int(m2_probe["port"])
                        next_implicit_m2 = 12223 if new_gw_ssh == 12222 else 12222
                        if next_implicit_m2 != cur_m2_ssh:
                            applied_updates["ports.mega2_ssh"] = cur_m2_ssh
                _raise_if_unrepresentable_for_apply(
                    unrepresentable_calibrated,
                    unrepresentable_bind_ips,
                    applied_updates,
                    probes,
                    unpublished_bridge_roles=unpublished_bridge_roles,
                )
                apply_input_state = copy.deepcopy(effective_state)
                if claimed_bridge_sources:
                    apply_input_state["_managed_bridge_sources"] = copy.deepcopy(claimed_bridge_sources)
                else:
                    apply_input_state.pop("_managed_bridge_sources", None)
                updated_state, url_report = schema.apply_port_updates(
                    apply_input_state,
                    applied_updates,
                    provenance=provenance,
                    schema=schema_map,
                    environ=environ,
                )
                probed_ips = {item["key"]: item["bind_ip"] for item in probes}
                eff_after = {
                    b["key"]: (b["bind_ip"], int(b["host_port"]))
                    for b in schema.resolve_port_bindings(updated_state, schema=schema_map)
                    if b["active"]
                }
                expected_after = {**calibrated_ports, **applied_updates}
                for upd_k, upd_p in expected_after.items():
                    exp_pair = (probed_ips.get(upd_k), int(upd_p))
                    if upd_k not in eff_after or eff_after.get(upd_k) != exp_pair:
                        raise ConfigError(
                            "PORT_CONFLICT" if upd_k not in eff_after or eff_after[upd_k][0] == exp_pair[0] else "INVALID_VALUE",
                            f"Applied update {upd_k}={exp_pair[0]}:{exp_pair[1]} did not take effect on an active role (effective {eff_after.get(upd_k)}).",
                            key=upd_k,
                        )
                _verify_applied_state_endpoints(updated_state, avoided_map=applied_updates)
                _raise_if_unresolved_host_invocations()
                merged_recomputed = {**calibrated_url_report["recomputed"], **url_report["recomputed"]}
                merged_preserved = sorted(set(calibrated_url_report["preserved_explicit"]) | set(url_report["preserved_explicit"]))
                return {
                    "ok": True,
                    "probes": probes,
                    "conflicts": conflicts,
                    "exempt": exempt,
                    "suggestions": suggestions,
                    "state": updated_state,
                    "recomputed_urls": merged_recomputed,
                    "preserved_explicit": merged_preserved,
                }
            return {
                "ok": False,
                "probes": probes,
                "conflicts": conflicts,
                "exempt": exempt,
                "suggestions": suggestions,
                "recomputed_urls": {},
                "preserved_explicit": [],
            }
        parts = [
            f"{item['key']} on {item['bind_ip']}:{item['port']} (service {item['service']})"
            for item in conflicts
        ]
        raise ConfigError(
            "PORT_IN_USE",
            "Active host port conflict (port already in use by external listener): " + "; ".join(parts) + ".",
            key=conflicts[0]["key"],
            details={"conflicts": conflicts, "probes": probes},
        )

    result = {
        "ok": True,
        "probes": probes,
        "conflicts": [],
        "exempt": exempt,
        "suggestions": {},
        "recomputed_urls": {},
        "preserved_explicit": [],
    }
    if apply_avoidance:
        _raise_if_unrepresentable_for_apply(
            unrepresentable_calibrated,
            unrepresentable_bind_ips,
            {},
            probes,
            unpublished_bridge_roles=unpublished_bridge_roles,
        )
        _verify_applied_state_endpoints(effective_state, avoided_map=None)
        state_out = copy.deepcopy(effective_state)
        if claimed_bridge_sources:
            state_out["_managed_bridge_sources"] = copy.deepcopy(claimed_bridge_sources)
        else:
            state_out.pop("_managed_bridge_sources", None)
        result["state"] = state_out
        result["recomputed_urls"] = calibrated_url_report["recomputed"]
        result["preserved_explicit"] = calibrated_url_report["preserved_explicit"]
    _raise_if_unresolved_host_invocations()
    return result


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
        if line == "    healthcheck:" and cur_svc in ("mega2", "megaui-next", "website-next", "megaui-collab"):
            in_section = "healthcheck"
            continue
        if line == "    environment:" and cur_svc in ("megaui-next", "website-next", "megaui-collab"):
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


def model_from_compose_config(
    config,
    project,
    authority_root,
    platform=None,
    orb_project=None,
    adopt_existing_networks=None,
):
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
    adopted = adopt_existing_networks or {}
    networks = {}
    for name, body in raw_networks.items():
        if _is_external_resource(body):
            continue
        if name in adopted:
            net_name = _validate_safe_text(
                adopted[name],
                key="deployment.project_name",
                message="expected a valid existing network name",
            )
            networks[name] = {"external": True, "name": net_name}
        else:
            networks[name] = {}
    volumes = {
        name: {}
        for name, body in raw_volumes.items()
        if not _is_external_resource(body)
    }
    if not networks and not raw_networks:
        networks = {"default": {}}
    model = {"services": services, "networks": networks, "volumes": volumes}
    apply_macos_orb_isolation(model, config, orb_project or clean_project, platform=platform)
    return stamp_labels(model, clean_project, authority_root)


def _detect_repo_root():
    """Locate the checkout that owns the root Compose templates (never a temp runtime dir)."""
    raw_file = globals().get("__file__")
    if not raw_file:
        return None
    here = Path(raw_file).resolve()
    if here.name != "compose_gen.py":
        return None
    py_dir = here.parent
    deploy_dir = py_dir.parent
    scripts_dir = deploy_dir.parent
    if py_dir.name != "py" or deploy_dir.name != "deploy_local" or scripts_dir.name != "scripts":
        return None
    repo = scripts_dir.parent
    if os.path.isfile(str(repo / ROOT_COMPOSE_NAMES[0])):
        return repo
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
    if text.lstrip().startswith("{"):
        try:
            doc = json.loads(text)
        except (ValueError, TypeError):
            return False
        if not isinstance(doc, dict):
            return False
        services = doc.get("services")
        role_cfg = services.get(role) if isinstance(services, dict) else None
        volumes = role_cfg.get("volumes") if isinstance(role_cfg, dict) else None
        if isinstance(volumes, list):
            for item in volumes:
                if isinstance(item, dict):
                    item_type = item.get("type")
                    src = item.get("source")
                    if isinstance(src, str) and src and (item_type is None or item_type == "bind"):
                        candidates.append(src.replace("$$", "$"))
                elif isinstance(item, str):
                    host_part, sep, _ = item.partition(":/")
                    if sep and host_part.startswith("/"):
                        candidates.append(host_part.replace("$$", "$"))
    else:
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
    """Extract only top-level Compose `services:` mapping keys from YAML or JSON, ignoring labels/paths/comments."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return set()
    if text.lstrip().startswith("{"):
        try:
            doc = json.loads(text)
        except (ValueError, TypeError):
            return set()
        services = doc.get("services") if isinstance(doc, dict) else None
        return {str(k) for k in services.keys()} if isinstance(services, dict) else set()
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


def _load_port_state_document(state, state_json, *, accept_managed_sources=True, preserve_provenance=False):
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
        seen_saved = set()
        for key, value in doc["values"].items():
            canon = schema.DEPRECATED_KEY_ALIASES.get(key, key)
            legacy_persisted_ok = key == "feishu.client_id" and canon == schema.FEISHU_APP_ID
            if canon not in schema.OPTIONS or (not schema.OPTIONS[canon]["persist"] and not legacy_persisted_ok):
                raise ConfigError("UNKNOWN_SAVED_OPTION", "Saved state contains an undeclared or nonpersistent key.", key)
            if canon in seen_saved:
                raise ConfigError("DUPLICATE_CONFIG_KEY", f"Saved state contains duplicate key or alias {key!r}.", canon)
            seen_saved.add(canon)
            schema.apply_value(state, canon, value, "saved", environ={})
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
        if not (set(doc) <= {"values", "value_states", "provenance", "paths", "managed_bridge_sources", "traces_ops", "prior_saved_observed"}):
            raise ConfigError("INVALID_SAVED_STATE", "Port state JSON has unexpected top-level keys.")
        prior_saved_observed = False
        if "prior_saved_observed" in doc:
            if not isinstance(doc["prior_saved_observed"], bool):
                raise ConfigError("INVALID_SAVED_STATE", "Port state JSON has invalid prior_saved_observed.")
            prior_saved_observed = doc["prior_saved_observed"]
        traces_ops = None
        if "traces_ops" in doc:
            raw_traces_ops = doc["traces_ops"]
            if (
                not isinstance(raw_traces_ops, dict)
                or any(
                    k not in schema._DL08_TRACE_KEYS or v not in ("set", "unset")
                    for k, v in raw_traces_ops.items()
                )
            ):
                raise ConfigError("INVALID_SAVED_STATE", "Port state JSON has invalid traces_ops.")
            traces_ops = dict(raw_traces_ops)
        managed_sources = None
        if "managed_bridge_sources" in doc:
            managed_sources = _validate_managed_bridge_sources(
                doc["managed_bridge_sources"],
                error_code="INVALID_SAVED_STATE",
            )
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

        required_keys = {k for k in schema.OPTIONS if k not in schema.DEPRECATED_KEY_ALIASES}
        missing_keys = sorted(k for k in required_keys if k not in values)
        if missing_keys:
            raise ConfigError(
                "INVALID_SAVED_STATE",
                f"Full state document is missing required key {missing_keys[0]!r}.",
                key=missing_keys[0],
            )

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

        has_explicit_restart = any(
            vstates.get(r_key) in ("explicit", "explicit-empty")
            for r_key in ("runtime.restart_policy", "images.restart_policy")
        )
        if has_explicit_restart:
            for r_key in ("runtime.restart_policy", "images.restart_policy"):
                if vstates.get(r_key) == "explicit-empty":
                    schema.coerce_value(r_key, values.get(r_key), environ={})
            restart_winner = schema.resolve_restart_policy(
                {"values": values, "value_states": vstates, "provenance": prov}
            )
            schema.apply_value(state, "runtime.restart_policy", restart_winner, "saved", environ={})

        for key, value in values.items():
            canon = schema.DEPRECATED_KEY_ALIASES.get(key, key)
            if key in schema.DEPRECATED_KEY_ALIASES and canon in values:
                continue
            if canon in ("runtime.restart_policy", "images.restart_policy"):
                continue
            if schema.OPTIONS[canon]["secret"] and value == schema.REDACTED:
                continue
            is_trace_unset = (
                preserve_provenance
                and canon in schema._DL08_TRACE_KEYS
                and vstates[key] == "unset"
                and prov.get(key) not in (None, "default", "saved")
            )
            if vstates[key] not in ("explicit", "explicit-empty") and not is_trace_unset:
                continue
            if canon == schema.FEISHU_OTP_KEY or (preserve_provenance and canon in schema._DL08_TRACE_KEYS):
                target_prov = prov.get(key) or "saved"
            elif prov.get(key) == "generated":
                target_prov = "generated"
            else:
                target_prov = mapped_ssh_prov.get(canon, "saved")
            schema.apply_value(state, canon, value, target_prov, environ={})
        if accept_managed_sources and managed_sources:
            state["_managed_bridge_sources"] = managed_sources
        if traces_ops:
            state["_dl08_trace_ops"] = traces_ops
        if prior_saved_observed:
            state["_dl08_prior_saved"] = True
        return

    schema.apply_mapping(state, doc, "saved", environ={})


def _parse_port_cli_state(items, *, base_config=None, allow_prior=False, defer_port_validation=False, active_only=False):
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
        _load_port_state_document(state, state_json, accept_managed_sources=True)
    if cli_values:
        schema.apply_mapping(state, cli_values, "cli", environ={})
    if base_config is not None:
        state = _reconcile_base_platform_and_mode(state, base_config, run_derive=False, active_only=active_only)
    schema.derive_values(state, environ={}, validate_ports=not defer_port_validation, require_external_secrets=False)

    prior_state = None
    if prior_state_json is not None:
        prior_state = schema._blank_state()
        _load_port_state_document(prior_state, prior_state_json, accept_managed_sources=False)
        prior_state = _prepare_prior_state(prior_state, base_config, run_derive=False, active_only=active_only)
        schema.derive_values(prior_state, environ={}, require_external_secrets=False)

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


def _parse_probe_ports_args(argv):
    extra_rest = []
    base_json = None
    exempt_project = None
    authority_root = None
    exempt_bindings = []
    auto_avoid = False
    apply_avoidance = False
    provenance = "cli"
    i = 0
    while i < len(argv):
        flag = argv[i]
        if flag == "--auto-avoid":
            auto_avoid = True
            i += 1
            continue
        if flag == "--apply-avoidance":
            apply_avoidance = True
            i += 1
            continue
        if flag in ("--base-json", "--exempt-project", "--authority-root", "--exempt-binding", "--provenance"):
            if i + 1 >= len(argv) or not argv[i + 1]:
                raise ConfigError("INVALID_VALUE", f"Missing value for {flag}.")
            val = argv[i + 1]
            if flag == "--base-json":
                base_json = val
            elif flag == "--exempt-project":
                exempt_project = val
            elif flag == "--authority-root":
                authority_root = val
            elif flag == "--exempt-binding":
                exempt_bindings.append(_parse_bind_spec(val, flag_name="--exempt-binding"))
            elif flag == "--provenance":
                provenance = val
            i += 2
            continue
        extra_rest.append(flag)
        if flag in ("--platform", "--mode", "--scope", "--bind-ip", "--ssh-enabled", "--state-json", "--set"):
            if i + 1 < len(argv):
                extra_rest.append(argv[i + 1])
            i += 2
            continue
        i += 1
    base_config = None
    if base_json is not None:
        try:
            base_config = json.loads(Path(base_json).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
            raise ConfigError("INVALID_CONFIG", "Base Compose JSON could not be parsed.") from exc
        _validate_base_compose_config(base_config, active_only=True)
    state, _, quiet, _ = _parse_port_cli_state(
        extra_rest, base_config=base_config, allow_prior=False, defer_port_validation=(base_config is not None), active_only=True
    )
    return {
        "state": state,
        "base_config": base_config,
        "quiet": quiet,
        "exempt_project": exempt_project,
        "authority_root": authority_root,
        "exempt_bindings": exempt_bindings,
        "auto_avoid": auto_avoid,
        "apply_avoidance": apply_avoidance,
        "provenance": provenance,
    }


def check_single_port(bind_ip, port, *, project=None, authority_root=None, docker_bin="docker"):
    """Check a single `(bind_ip, port)` for availability or project self-ownership."""
    norm_ip = _validate_probe_ipv4(bind_ip)
    port_int = _validate_probe_port(port)
    probe = probe_tcp_bind(norm_ip, port_int)
    if probe["available"]:
        return ("available", 0)
    if probe["reason"] == "addr_not_avail":
        return ("addr_not_avail", 3)
    if probe["reason"] == "in_use":
        if project:
            try:
                exempt_list = discover_project_active_ports(
                    project,
                    authority_root=authority_root,
                    docker_bin=docker_bin,
                )
            except ConfigError:
                return ("unverified", 4)
            match, unverified_reason = _matching_exempt(norm_ip, port_int, exempt_list, docker_bin=docker_bin)
            if match is not None:
                return ("exempt_self", 0)
            if unverified_reason is not None:
                return ("unverified_self", 4)
        return ("occupied", 2)
    return ("probe_error", 2)


def _parse_suggest_port_args(argv):
    if len(argv) < 2:
        raise ConfigError("INVALID_VALUE", "suggest-port requires <bind_ip> <start_port>.")
    bind_ip = _validate_probe_ipv4(argv[0])
    raw_port = argv[1]
    if len(raw_port) > 5 or not re.fullmatch(r"[1-9][0-9]*", raw_port):
        raise ConfigError("INVALID_VALUE", f"Invalid start port for suggest-port: {raw_port!r}.")
    start_port = _validate_probe_port(int(raw_port))
    reserved = []
    i = 2
    while i < len(argv):
        if argv[i] == "--reserve":
            if i + 1 >= len(argv) or not argv[i + 1]:
                raise ConfigError("INVALID_VALUE", "Missing value for --reserve.")
            parsed = _parse_bind_spec(argv[i + 1], flag_name="--reserve")
            reserved.append((parsed["bind_ip"], parsed["port"]))
            i += 2
            continue
        raise SystemExit(f"unknown suggest-port flag: {argv[i]}")
    return bind_ip, start_port, reserved


def _parse_recompute_urls_args(argv):
    rest = []
    port_updates = {}
    provenance = "cli"
    i = 0
    while i < len(argv):
        flag = argv[i]
        if flag == "--port-change":
            if i + 1 >= len(argv) or "=" not in argv[i + 1]:
                raise ConfigError("INVALID_SET", "Expected KEY=PORT for --port-change.")
            raw_k, raw_v = argv[i + 1].split("=", 1)
            port_updates[raw_k] = raw_v
            i += 2
            continue
        if flag == "--provenance":
            if i + 1 >= len(argv) or not argv[i + 1]:
                raise ConfigError("INVALID_VALUE", "Missing value for --provenance.")
            provenance = argv[i + 1]
            i += 2
            continue
        rest.append(flag)
        if flag in ("--platform", "--mode", "--scope", "--bind-ip", "--ssh-enabled", "--state-json", "--set"):
            if i + 1 < len(argv):
                rest.append(argv[i + 1])
            i += 2
            continue
        i += 1
    state, _, quiet, _ = _parse_port_cli_state(rest, allow_prior=False)
    return state, port_updates, provenance, quiet


def _cli(argv):
    if not argv:
        raise SystemExit("compose_gen command required")
    command = argv[0]
    if command == "probe-ports":
        opts = _parse_probe_ports_args(argv[1:])
        res = probe_active_ports(
            opts["state"],
            config=opts["base_config"],
            exempt_bindings=opts["exempt_bindings"],
            project=opts["exempt_project"],
            authority_root=opts["authority_root"],
            auto_avoid=opts["auto_avoid"],
            apply_avoidance=opts["apply_avoidance"],
            provenance=opts["provenance"],
        )
        if not res["ok"]:
            parts = [
                f"{item['key']} on {item['bind_ip']}:{item['port']} (suggest {item.get('suggested_port')})"
                for item in res["conflicts"]
            ]
            raise ConfigError(
                "PORT_IN_USE",
                "Active host port conflict (unresolved; suggested replacements attached): " + "; ".join(parts) + ".",
                key=res["conflicts"][0]["key"],
                details={
                    "conflicts": res["conflicts"],
                    "probes": res["probes"],
                    "suggestions": res["suggestions"],
                },
            )
        if not opts["quiet"]:
            payload = dict(res)
            if "state" in payload:
                raw_state = payload["state"]
                state_doc = schema.state_document(raw_state, redact=True)
                managed_sources = raw_state.get("_managed_bridge_sources")
                if isinstance(managed_sources, dict) and managed_sources:
                    state_doc["managed_bridge_sources"] = copy.deepcopy(managed_sources)
                payload["state"] = state_doc
            sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        return 0
    if command == "suggest-port":
        bind_ip, start_port, reserved = _parse_suggest_port_args(argv[1:])
        sug = find_available_port(bind_ip, start_port, reserved_bindings=reserved)
        sys.stdout.write(f"{sug}\n")
        return 0
    if command == "check-port":
        if len(argv) < 3:
            raise ConfigError("INVALID_VALUE", "check-port requires <bind_ip> <port>.")
        chk_ip = _validate_probe_ipv4(argv[1])
        raw_p = argv[2]
        if len(raw_p) > 5 or not re.fullmatch(r"[1-9][0-9]*", raw_p):
            raise ConfigError("INVALID_VALUE", f"Invalid port for check-port: {raw_p!r}.")
        chk_port = _validate_probe_port(int(raw_p))
        chk_proj = None
        chk_auth = None
        i = 3
        while i < len(argv):
            flag = argv[i]
            if flag == "--exempt-project":
                if i + 1 >= len(argv) or not argv[i + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --exempt-project.")
                chk_proj = argv[i + 1]
                i += 2
                continue
            if flag == "--authority-root":
                if i + 1 >= len(argv) or not argv[i + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --authority-root.")
                chk_auth = argv[i + 1]
                i += 2
                continue
            raise SystemExit(f"unknown check-port flag: {flag}")
        status_label, rc_code = check_single_port(chk_ip, chk_port, project=chk_proj, authority_root=chk_auth)
        sys.stdout.write(f"{status_label}\n")
        return rc_code
    if command == "recompute-urls":
        state, port_updates, provenance, quiet = _parse_recompute_urls_args(argv[1:])
        updated, report = schema.apply_port_updates(state, port_updates, provenance=provenance, environ={})
        if not quiet:
            state_doc = schema.state_document(updated, redact=True)
            managed_sources = updated.get("_managed_bridge_sources")
            if isinstance(managed_sources, dict) and managed_sources:
                state_doc["managed_bridge_sources"] = copy.deepcopy(managed_sources)
            payload = {
                "state": state_doc,
                **report,
            }
            sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        return 0
    if command == "labels-override":
        raw_args = list(argv[1:])
        adopt_nets = {}
        filtered_args = []
        idx = 0
        while idx < len(raw_args):
            if raw_args[idx] == "--adopt-existing-network":
                if idx + 1 >= len(raw_args) or "=" not in raw_args[idx + 1]:
                    raise ConfigError("INVALID_VALUE", "Expected key=network for --adopt-existing-network.")
                net_key, net_name = raw_args[idx + 1].split("=", 1)
                if not net_key or not net_name:
                    raise ConfigError("INVALID_VALUE", "Expected non-empty key=network for --adopt-existing-network.")
                adopt_nets[net_key] = net_name
                idx += 2
                continue
            filtered_args.append(raw_args[idx])
            idx += 1
        pos, platform, legacy_default, explicit_orb, _source_path = _split_cli_flags(filtered_args)
        if len(pos) == 4:
            config = json.loads(Path(pos[0]).read_text(encoding="utf-8"))
            orb_project = explicit_orb or (schema.DEFAULT_PROJECT if legacy_default else pos[1])
            model = model_from_compose_config(
                config,
                pos[1],
                pos[2],
                platform=platform,
                orb_project=orb_project,
                adopt_existing_networks=adopt_nets,
            )
            allow_empty_vols = len(model["volumes"]) == 0
            allow_empty_nets = len(model["networks"]) == 0 and any(
                _is_external_resource(v) for v in (config.get("networks") or {}).values()
            )
            if count_label_gaps(
                model,
                allow_empty_volumes=allow_empty_vols,
                allow_empty_networks=allow_empty_nets,
            ) != 0:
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
        active_roles = []
        active_roles_explicit = False
        rest = []
        i = 1
        while i < len(argv):
            flag = argv[i]
            if flag == "--active-roles-explicit":
                active_roles_explicit = True
                i += 1
                continue
            if flag == "--active-role":
                if i + 1 >= len(argv) or not argv[i + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --active-role.")
                active_roles.append(argv[i + 1])
                active_roles_explicit = True
                i += 2
                continue
            rest.append(flag)
            if flag in ("--platform", "--mode", "--scope", "--bind-ip", "--ssh-enabled", "--state-json", "--set"):
                if i + 1 < len(argv):
                    rest.append(argv[i + 1])
                i += 2
                continue
            i += 1
        state, _, quiet, _ = _parse_port_cli_state(rest, defer_port_validation=active_roles_explicit)
        bindings = schema.validate_port_bindings(state, active_roles=set(active_roles) if active_roles_explicit else None)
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
    if command == "state-from-env" and len(argv) >= 2:
        dest_arg = argv[1]
        cfg_path = None
        state_json = None
        cli_ops = []
        idx = 2
        while idx < len(argv):
            flag = argv[idx]
            if flag == "--config":
                if idx + 1 >= len(argv) or not argv[idx + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --config.")
                cfg_path = argv[idx + 1]
                idx += 2
            elif flag == "--state-json":
                if idx + 1 >= len(argv) or not argv[idx + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --state-json.")
                state_json = argv[idx + 1]
                idx += 2
            elif flag == "--set":
                if idx + 1 >= len(argv) or "=" not in argv[idx + 1]:
                    raise ConfigError("INVALID_SET", "Expected KEY=VALUE for --set.")
                cli_ops.append(("set", argv[idx + 1]))
                idx += 2
            elif flag == "--unset":
                if idx + 1 >= len(argv) or not argv[idx + 1]:
                    raise ConfigError("INVALID_SET", "Expected KEY for --unset.")
                cli_ops.append(("unset", argv[idx + 1]))
                idx += 2
            else:
                raise SystemExit(f"unknown state-from-env flag: {flag}")
        state = state_from_env(os.environ, config_path=cfg_path, cli_ops=cli_ops, state_json=state_json)
        payload_doc = {
            "values": state["values"],
            "value_states": state["value_states"],
            "provenance": state["provenance"],
        }
        if state.get("_dl08_trace_ops"):
            payload_doc["traces_ops"] = state["_dl08_trace_ops"]
        if state.get("_dl08_prior_saved"):
            payload_doc["prior_saved_observed"] = True
        payload_text = json.dumps(payload_doc, ensure_ascii=False, sort_keys=True) + "\n"
        write_generated(dest_arg, payload_text, mode=0o600)
        return 0
    if command == "commit-traces-identity" and len(argv) >= 2:
        state_file = Path(argv[1])
        backup_out = None
        meta_out = None
        recovery_out = None
        idx = 2
        while idx < len(argv):
            flag = argv[idx]
            if flag == "--backup-out":
                if idx + 1 >= len(argv) or not argv[idx + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --backup-out.")
                backup_out = Path(argv[idx + 1])
                idx += 2
            elif flag == "--meta-out":
                if idx + 1 >= len(argv) or not argv[idx + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --meta-out.")
                meta_out = Path(argv[idx + 1])
                idx += 2
            elif flag == "--recovery-out":
                if idx + 1 >= len(argv) or not argv[idx + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --recovery-out.")
                recovery_out = Path(argv[idx + 1])
                idx += 2
            else:
                raise SystemExit(f"unknown commit-traces-identity flag: {flag}")
        state = load_state_document(state_file, preserve_provenance=True)
        trace_ops = state.get("_dl08_trace_ops") or {}
        trace_cli_ops = [
            ("set", f"{k}=") if op == "set" else ("unset", k)
            for k, op in trace_ops.items()
        ]

        def _rewrite_prepared_doc(committed_state, tx_meta):
            payload_doc = {
                "values": committed_state["values"],
                "value_states": committed_state["value_states"],
                "provenance": committed_state["provenance"],
            }
            if trace_ops:
                payload_doc["traces_ops"] = trace_ops
            if committed_state.get("_dl08_prior_saved") or tx_meta.get("post_exists"):
                payload_doc["prior_saved_observed"] = True
            payload_text = json.dumps(payload_doc, ensure_ascii=False, sort_keys=True) + "\n"
            write_generated(state_file, payload_text, mode=0o600)

        schema.dl08_persist_traces_identity(
            state,
            environ=os.environ,
            cli_ops=trace_cli_ops,
            backup_out=backup_out,
            meta_out=meta_out,
            recovery_out=recovery_out,
            on_commit=_rewrite_prepared_doc,
        )
        return 0
    if command == "dl08-state-check" and len(argv) in (4, 5):
        payload = _dl08_read_staged_override_bytes(argv[4], environ=os.environ) if len(argv) == 5 else None
        saved_checked = schema._assert_no_symlink_path(Path(argv[1]), environ=os.environ)
        with schema.locked_saved_state(saved_checked, environ=os.environ) as checked_target:
            _dl08_verify_locked_state_and_override(
                checked_target,
                argv[2] == "1",
                argv[3],
                payload=payload,
                environ=os.environ,
            )
        return 0
    if command == "dl08-publish-override" and len(argv) == 6:
        payload = _dl08_read_staged_override_bytes(argv[4], environ=os.environ)
        dst_checked = schema._assert_no_symlink_path(Path(argv[5]), environ=os.environ)
        if os.path.lexists(dst_checked):
            st_dst = os.lstat(dst_checked)
            if not stat.S_ISREG(st_dst.st_mode):
                raise ConfigError("UNSAFE_PATH", "Target override path must be a regular file.")
        saved_checked = schema._assert_no_symlink_path(Path(argv[1]), environ=os.environ)
        with schema.locked_saved_state(saved_checked, environ=os.environ) as checked_target:
            _dl08_verify_locked_state_and_override(
                checked_target,
                argv[2] == "1",
                argv[3],
                payload=payload,
                environ=os.environ,
            )
            schema._dl08_atomic_write_bytes(dst_checked, payload, mode=0o600)
            st_post = os.lstat(dst_checked)
            if not stat.S_ISREG(st_post.st_mode) or stat.S_IMODE(st_post.st_mode) != 0o600 or dst_checked.read_bytes() != payload:
                raise ConfigError("OPERATION_FAILED", "Published override verification failed.")
        sys.stdout.write("PUBLISHED\n")
        return 0
    if command == "dl08-state-restore" and len(argv) in (6, 7, 10, 11):
        from deploy_local.py import config_loader

        saved_path = Path(argv[1])
        committed_exists = argv[2] == "1"
        committed_sha = argv[3]
        pre_exists = argv[4] == "1"
        backup_arg = argv[5]
        committed_gen = int(argv[6]) if len(argv) >= 7 and argv[6] != "" else None
        has_pre_gen_info = len(argv) >= 10
        pre_sha = argv[7] if has_pre_gen_info else ("" if not pre_exists else None)
        pre_gen_exists = (argv[8] == "1") if has_pre_gen_info else False
        pre_gen = int(argv[9]) if has_pre_gen_info and argv[9] != "" else 0
        recovery_phase = argv[10] if len(argv) == 11 and argv[10] != "" else "commit"
        if recovery_phase not in ("gen_only", "commit"):
            raise ConfigError("INVALID_VALUE", f"Unknown recovery phase: {recovery_phase}")
        with schema.locked_saved_state(saved_path, environ=os.environ) as checked_target:
            exists = config_loader.saved_state_exists(checked_target, environ=os.environ)
            sha256_hex = hashlib.sha256(checked_target.read_bytes()).hexdigest() if exists else ""
            live_gen, live_gen_bytes = schema._dl08_read_traces_gen_bytes(checked_target, environ=os.environ)
            live_gen_exists = live_gen_bytes is not None
            gen_only_matches = (
                has_pre_gen_info
                and committed_gen is not None
                and live_gen_exists
                and live_gen == committed_gen
                and exists == pre_exists
                and pre_sha is not None
                and sha256_hex == pre_sha
                and (not pre_gen_exists or pre_gen != committed_gen)
            )
            if gen_only_matches:
                if pre_gen_exists:
                    schema._dl08_write_traces_gen(checked_target, pre_gen, environ=os.environ)
                else:
                    schema._dl08_unlink_traces_gen(checked_target, environ=os.environ)
                return 0
            if recovery_phase == "gen_only":
                # Phase 1 only authorizes generation cleanup; never delete or roll back deploy-state.json.
                return 0
            post_matches = (
                exists == committed_exists
                and sha256_hex == committed_sha
                and (committed_gen is None or live_gen == committed_gen)
            )
            if not post_matches:
                # Never overwrite a later concurrent writer.
                return 0
            if not pre_exists:
                unlinked = False
                try:
                    os.unlink(checked_target)
                    unlinked = True
                except FileNotFoundError:
                    pass
                if unlinked:
                    if has_pre_gen_info and pre_gen_exists:
                        schema._dl08_write_traces_gen(checked_target, pre_gen, environ=os.environ)
                    else:
                        schema._dl08_unlink_traces_gen(checked_target, environ=os.environ)
                    dir_fd = os.open(checked_target.parent, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                return 0

            def _fail_restore(code, message):
                err_obj = ConfigError(code, message)
                sys.stderr.write(json.dumps(err_obj.as_dict(), ensure_ascii=False, sort_keys=True) + "\n")
                return 2

            if has_pre_gen_info and not pre_sha:
                return _fail_restore(
                    "INVALID_SAVED_STATE",
                    "Missing pre_sha256 for state backup verification; refusing to overwrite live state.",
                )
            if not backup_arg:
                return _fail_restore(
                    "INVALID_SAVED_STATE",
                    "Missing backup path for state restore.",
                )
            try:
                backup_checked = schema._assert_no_symlink_path(
                    Path(backup_arg),
                    environ=os.environ,
                    label="backup",
                )
            except ConfigError as exc:
                sys.stderr.write(json.dumps(exc.as_dict(), ensure_ascii=False, sort_keys=True) + "\n")
                return 2

            read_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            bak_fd = -1
            try:
                bak_fd = os.open(backup_checked, read_flags)
            except OSError as exc:
                return _fail_restore(
                    "INVALID_SAVED_STATE",
                    f"Cannot open backup file for state restore: {exc}",
                )
            try:
                st_bak = os.fstat(bak_fd)
                if not stat.S_ISREG(st_bak.st_mode):
                    return _fail_restore(
                        "UNSAFE_PATH",
                        "Backup path for state restore must be a regular file.",
                    )
                with os.fdopen(bak_fd, "rb") as bak_handle:
                    bak_fd = -1
                    raw_bytes = bak_handle.read()
            except OSError as exc:
                return _fail_restore(
                    "INVALID_SAVED_STATE",
                    f"Cannot read backup file for state restore: {exc}",
                )
            finally:
                if bak_fd >= 0:
                    os.close(bak_fd)
            if not raw_bytes:
                return _fail_restore(
                    "INVALID_SAVED_STATE",
                    "Backup file for state restore is empty; refusing to overwrite live state.",
                )
            actual_pre_sha = hashlib.sha256(raw_bytes).hexdigest()
            if pre_sha is not None and actual_pre_sha != pre_sha:
                return _fail_restore(
                    "INVALID_SAVED_STATE",
                    "Backup file SHA-256 mismatch; refusing to overwrite live state.",
                )
            fd, temporary = tempfile.mkstemp(prefix=checked_target.name + ".tmp-", dir=checked_target.parent)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(raw_bytes)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, checked_target)
                dir_fd = os.open(checked_target.parent, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except BaseException:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
                raise
        return 0
    if command == "render-state" and len(argv) >= 3:
        state = load_state_document(Path(argv[1]))
        dest_arg = argv[2]
        base_config = None
        images_only = False
        idx = 3
        while idx < len(argv):
            flag = argv[idx]
            if flag == "--base-json":
                if idx + 1 >= len(argv) or not argv[idx + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --base-json.")
                base_config = _load_base_config_json(argv[idx + 1])
                idx += 2
            elif flag == "--images-only":
                images_only = True
                idx += 1
            else:
                raise SystemExit(f"unknown render-state flag: {flag}")
        dest_path = assert_writable_output(dest_arg)
        rc, info = _dl28_commit_rendered(state, dest_path, config=base_config, images_only=images_only)
        if rc != 0:
            raise info["error"]
        return 0
    if command == "prepare-state" and len(argv) >= 3:
        state = load_state_document(Path(argv[1]))
        dest_arg = argv[2]
        probe_ports = True
        exempt_project = None
        authority_root = None
        base_config = None
        images_only = False
        dest_ephemeral = False
        otp_meta_out = None
        expect_pre_sha = None
        idx = 3
        while idx < len(argv):
            flag = argv[idx]
            if flag == "--no-probe":
                probe_ports = False
                idx += 1
            elif flag == "--images-only":
                images_only = True
                idx += 1
            elif flag == "--ephemeral-dest":
                dest_ephemeral = True
                idx += 1
            elif flag == "--otp-meta-out":
                if idx + 1 >= len(argv) or not argv[idx + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --otp-meta-out.")
                otp_meta_out = argv[idx + 1]
                idx += 2
            elif flag == "--expect-pre-sha":
                if idx + 1 >= len(argv):
                    raise ConfigError("INVALID_VALUE", "Missing value for --expect-pre-sha.")
                expect_pre_sha = argv[idx + 1]
                idx += 2
            elif flag == "--base-json":
                if idx + 1 >= len(argv) or not argv[idx + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --base-json.")
                base_config = _load_base_config_json(argv[idx + 1])
                idx += 2
            elif flag == "--exempt-project":
                if idx + 1 >= len(argv) or not argv[idx + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --exempt-project.")
                exempt_project = argv[idx + 1]
                idx += 2
            elif flag == "--authority-root":
                if idx + 1 >= len(argv) or not argv[idx + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --authority-root.")
                authority_root = argv[idx + 1]
                idx += 2
            else:
                raise SystemExit(f"unknown prepare-state flag: {flag}")
        rc, info = prepare_dlwb_override(
            state,
            dest_arg,
            probe_ports=probe_ports,
            exempt_project=exempt_project,
            authority_root=authority_root,
            config=base_config,
            images_only=images_only,
            dest_ephemeral=dest_ephemeral,
            otp_meta_out=otp_meta_out,
            expect_pre_sha=expect_pre_sha,
        )
        if rc != 0:
            err_obj = info.get("error")
            if isinstance(err_obj, ConfigError):
                raise err_obj
            raise ConfigError("PORT_IN_USE", info.get("message") or "port conflict", key=(info.get("keys") or [None])[0])
        return 0
    if command == "emit-ports" and len(argv) <= 2:
        if len(argv) == 2:
            state = load_state_document(Path(argv[1]))
        else:
            state = schema.initial_state()
            schema.apply_value(state, "deployment.mode", "storage-only", "cli")
            schema.apply_value(state, "deployment.platform", "linux", "cli")
            schema.apply_value(state, "ports.postgres", 25433, "cli")
        sys.stdout.write(emit_ports(build_model(state)))
        return 0
    if command == "probe-state" and len(argv) >= 2:
        state = load_state_document(Path(argv[1]))
        exempt_project = None
        authority_root = None
        idx = 2
        while idx < len(argv):
            flag = argv[idx]
            if flag == "--exempt-project":
                if idx + 1 >= len(argv) or not argv[idx + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --exempt-project.")
                exempt_project = argv[idx + 1]
                idx += 2
            elif flag == "--authority-root":
                if idx + 1 >= len(argv) or not argv[idx + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --authority-root.")
                authority_root = argv[idx + 1]
                idx += 2
            else:
                raise SystemExit(f"unknown probe-state flag: {flag}")
        res = probe_active_ports(state, project=exempt_project, authority_root=authority_root)
        if not res["ok"]:
            names = " ".join(item["key"] for item in res["conflicts"])
            raise ConfigError("PORT_IN_USE", f"occupied host port for {names}", key=res["conflicts"][0]["key"])
        return 0
    if command == "verify-override" and len(argv) >= 3:
        state = load_state_document(Path(argv[1]))
        override_arg = argv[2]
        base_config = None
        images_only = False
        idx = 3
        while idx < len(argv):
            flag = argv[idx]
            if flag == "--base-json":
                if idx + 1 >= len(argv) or not argv[idx + 1]:
                    raise ConfigError("INVALID_VALUE", "Missing value for --base-json.")
                base_config = _load_base_config_json(argv[idx + 1])
                idx += 2
            elif flag == "--images-only":
                images_only = True
                idx += 1
            else:
                raise SystemExit(f"unknown verify-override flag: {flag}")
        verify_images_override(state, override_arg, config=base_config, images_only=images_only)
        return 0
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


_HARDENED_RUSTFS_INIT_ENTRYPOINT = [
    "/bin/sh",
    "-ec",
    '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && '
    "/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity",
]
_KNOWN_RUSTFS_INIT_COMMANDS = frozenset(
    {
        "/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret && "
        "/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity",
        "/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret",
        '/usr/bin/rc alias set local http://rustfs:9000 rustfs $$RUSTFS_SECRET_KEY && '
        "/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity",
        '/usr/bin/rc alias set local http://rustfs:9000 rustfs "$$RUSTFS_SECRET_KEY" && '
        "/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity",
        '/usr/bin/rc alias set local http://rustfs:9000 rustfs $RUSTFS_SECRET_KEY && '
        "/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity",
        '/usr/bin/rc alias set local http://rustfs:9000 rustfs "$RUSTFS_SECRET_KEY" && '
        "/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity",
        '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && '
        "/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity",
        '/usr/bin/rc alias set local http://rustfs:9000 "$RUSTFS_ACCESS_KEY" "$RUSTFS_SECRET_KEY" && '
        "/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity",
        '/usr/bin/rc alias set local http://rustfs:9000 $$RUSTFS_ACCESS_KEY $$RUSTFS_SECRET_KEY && '
        "/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity",
        '/usr/bin/rc alias set local http://rustfs:9000 $RUSTFS_ACCESS_KEY $RUSTFS_SECRET_KEY && '
        "/usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity",
    }
)


def _is_known_rustfs_init_entrypoint(entrypoint):
    if entrypoint is None:
        return True
    if isinstance(entrypoint, str):
        if not entrypoint.strip():
            return False
        try:
            parts = shlex.split(entrypoint)
        except ValueError:
            return False
    elif isinstance(entrypoint, (list, tuple)):
        if not entrypoint or not all(isinstance(part, str) for part in entrypoint):
            return False
        parts = list(entrypoint)
    else:
        return False
    if len(parts) != 3 or parts[0] not in ("/bin/sh", "sh") or parts[1] not in ("-c", "-ec"):
        return False
    return " ".join(parts[2].split()) in _KNOWN_RUSTFS_INIT_COMMANDS


def validate_rustfs_init_entrypoint(model):
    """Validate that rustfs-init (if present) uses a recognized entrypoint."""
    if not isinstance(model, dict):
        return
    services = model.get("services")
    if not isinstance(services, dict):
        return
    spec = services.get("rustfs-init")
    if isinstance(spec, dict) and not _is_known_rustfs_init_entrypoint(spec.get("entrypoint")):
        raise ConfigError(
            "UNSUPPORTED_RUSTFS_INIT_ENTRYPOINT",
            "Refusing to overwrite unrecognized custom rustfs-init.entrypoint.",
            key="services.rustfs-init.entrypoint",
        )


def secure_compose(model, root, env):
    """Strip plaintext service credentials and bind per-service raw env_files."""
    from deploy_local.py import secrets_mgr as sm

    validate_rustfs_init_entrypoint(model)
    # Union _dl28_web_secret_env_keys() as defense-in-depth alongside sm.SERVICE_KEYS
    # so web secrets stay stripped from inline compose even if WEB_SECRETS changes.
    stripped_keys = set(sm.SERVICE_KEYS) | set(_dl28_web_secret_env_keys())
    result = copy.deepcopy(model)
    root_path = Path(os.path.abspath(os.fspath(root)))
    for name, spec in result["services"].items():
        spec.pop("env_file", None)
        spec["environment"] = {k: v for k, v in (spec.get("environment") or {}).items() if k not in stripped_keys}
        if name in env:
            env_path = str(root_path / (name + ".env")).replace("$", "$$")
            spec["env_file"] = [{"path": env_path, "format": "raw"}]
        if name == "rustfs-init":
            spec["entrypoint"] = list(_HARDENED_RUSTFS_INIT_ENTRYPOINT)
    return result


def validate_website_db_init_command(model, *, target=None):
    """Validate that website-db-init uses the expected embedded PostgreSQL init command."""
    from deploy_local.py import secrets_mgr as sm

    if target is not None and not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9.-]{0,62}", target):
        raise sm.Refusal("INVALID_DATABASE_NAME")
    services = model.get("services") if isinstance(model, dict) else None
    spec = services.get("website-db-init") if isinstance(services, dict) else None
    if not isinstance(spec, dict) or ("entrypoint" in spec and spec.get("entrypoint") is not None):
        raise sm.Refusal("INVALID_WEBSITE_DB_INIT_COMMAND")
    command = spec.get("command")
    if isinstance(command, list) and tuple(command) == _WEBSITE_DB_INIT_KRD19_COMMAND:
        wdir = spec.get("working_dir")
        if wdir is not None and wdir != "/app":
            raise sm.Refusal("INVALID_WEBSITE_DB_INIT_COMMAND")
        return _WEBSITE_DB_INIT_KRD19_WRAPPER_SCRIPT
    if (
        not isinstance(command, list)
        or len(command) != 3
        or not all(isinstance(part, str) for part in command)
        or command[0] not in ("/bin/sh", "sh")
        or command[1] != "-ec"
    ):
        raise sm.Refusal("INVALID_WEBSITE_DB_INIT_COMMAND")
    script = command[2]
    if not _is_stock_website_db_init_script(script):
        raise sm.Refusal("INVALID_WEBSITE_DB_INIT_COMMAND")
    return script


def validate_mode_services(model, mode, *, external=False, prebuilt=False):
    """Ensure the Compose model contains active services required for mode and database policy."""
    from deploy_local.py import secrets_mgr as sm

    services = model.get("services") if isinstance(model, dict) else None
    if not isinstance(services, dict):
        raise sm.Refusal("INVALID_COMPOSE_MODEL")
    required = {"redis", "rustfs", "rustfs-init", "mega2"}
    if not external:
        required.add("postgres")
    if mode == "megaui":
        required.update(("megaui-next", "megaui-collab"))
        if not external or not prebuilt:
            required.add("website-db-init")
    elif mode != "storage-only":
        raise sm.Refusal("INVALID_MODE")
    active_services = {
        name
        for name, cfg in services.items()
        if isinstance(cfg, dict) and _compose_service_effective_replicas(cfg, service_name=name) > 0
    }
    if required - active_services:
        raise sm.Refusal("INVALID_COMPOSE_MODEL")


def _first_published_port_for_target(svc_cfg, target_port):
    if not isinstance(svc_cfg, dict):
        return None
    entries = _normalize_port_entries(svc_cfg.get("ports"))
    for _host_ip, pub_str, tgt, _proto, _raw in entries:
        if tgt == str(target_port) and pub_str:
            return str(pub_str)
    return None


def collect_external_base_ports(model):
    """Capture base host ports from an unmodified Compose model before external port overrides."""
    services = (model or {}).get("services") or {}
    base = {}
    redis_cfg = services.get("redis") or {}
    base["ports.redis"] = _first_published_port_for_target(redis_cfg, 6379) or "16380"
    rustfs_cfg = services.get("rustfs") or {}
    base["ports.rustfs_api"] = _first_published_port_for_target(rustfs_cfg, 9000) or "29000"
    mega2_cfg = services.get("mega2") or {}
    mega2_pub = _first_published_port_for_target(mega2_cfg, 8000)
    if mega2_pub:
        base["ports.mega2_http"] = mega2_pub
    else:
        ep_argv = _command_argv(mega2_cfg.get("entrypoint")) if mega2_cfg.get("entrypoint") is not None else []
        base_cmd = _command_argv(mega2_cfg.get("command"))
        peeled = (ep_argv + base_cmd)[_peel_init_wrapper_prefix(ep_argv + base_cmd) :]
        base["ports.mega2_http"] = _mega2_http_port_from_cmd(peeled, default="9000")
    web_cfg = services.get("megaui-next") or {}
    web_pub = _first_published_port_for_target(web_cfg, 7001)
    base["ports.web"] = web_pub or str(_env_as_dict(web_cfg.get("environment")).get("PORT") or "7001")
    collab_cfg = services.get("megaui-collab") or {}
    collab_pub = _first_published_port_for_target(collab_cfg, 7002)
    base["ports.collab"] = collab_pub or str(
        _env_as_dict(collab_cfg.get("environment")).get("MEGA_COLLAB_PORT") or "7002"
    )
    return base


_EXTERNAL_PORT_CLIENT_ENV_KEYS = {
    "ports.redis": (
        ("mega2", "MEGA_REDIS__URL"),
        ("mega2-snowflake-cutover", "MEGA_REDIS__URL"),
    ),
    "ports.rustfs_api": (
        ("mega2", "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"),
        ("mega2", "MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"),
        ("mega2-snowflake-cutover", "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"),
        ("megaui-next", "S3_ENDPOINT"),
        ("megaui-next", "S3_PUBLIC_URL"),
    ),
    "ports.mega2_http": (
        ("mega2", "MEGA2_PUBLIC_BASE_URL"),
        ("mega2", "MEGA_LFS__SSH__HTTP_URL"),
        ("megaui-next", "MEGA2_PUBLIC_BASE_URL"),
    ),
    "ports.web": (
        ("megaui-next", "APP_BASE_URL"),
        ("megaui-next", "BETTER_AUTH_URL"),
        ("megaui-next", "BETTER_AUTH_TRUSTED_ORIGINS"),
        ("mega2", "MEGA_OAUTH__WEBSITE_API_BASE_URL"),
        ("mega2", "MEGA_OAUTH__ALLOWED_CORS_ORIGINS"),
        ("mega2-snowflake-cutover", "MEGA_OAUTH__WEBSITE_API_BASE_URL"),
        ("mega2-snowflake-cutover", "MEGA_OAUTH__ALLOWED_CORS_ORIGINS"),
        ("megaui-collab", "MEGA_COLLAB_AUTHZ_URL"),
    ),
    "ports.collab": (
        ("megaui-next", "NEXT_PUBLIC_MEGA_COLLAB_PUBLIC_URL"),
        ("megaui-next", "MEGA_COLLAB_INTERNAL_URL"),
        ("megaui-next", "MEGA_COLLAB_BROWSER_URL"),
    ),
}


def apply_external_port_env_updates(state, model, base_ports):
    """Rewrite loopback client URLs in `model` when external deployment overrides service ports."""
    services = (model or {}).get("services") or {}
    bindings = schema.validate_port_bindings(state)
    new_ports = {b["key"]: str(b["host_port"]) for b in bindings if b["active"]}
    for role_key, targets in _EXTERNAL_PORT_CLIENT_ENV_KEYS.items():
        old_port = str((base_ports or {}).get(role_key) or "")
        new_port = str(new_ports.get(role_key) or "")
        if not old_port or not new_port or old_port == new_port:
            continue
        pattern = re.compile(r"(127\.0\.0\.1|localhost):" + re.escape(old_port) + r"(?![0-9])")
        for svc_name, env_key in targets:
            svc_spec = services.get(svc_name)
            if not isinstance(svc_spec, dict):
                continue
            env_raw = svc_spec.get("environment")
            if isinstance(env_raw, list):
                env_map = _env_as_dict(env_raw)
                svc_spec["environment"] = env_map
            elif isinstance(env_raw, dict):
                env_map = env_raw
            else:
                continue
            if env_key not in env_map or env_map[env_key] is None:
                continue
            cur_val = str(env_map[env_key])
            upd_val = pattern.sub(lambda m: f"{m.group(1)}:{new_port}", cur_val)
            if upd_val != cur_val:
                env_map[env_key] = upd_val


def external_compose(model, root, plan, env, *, project=None):
    """DL-27: strip the built-in PostgreSQL service graph for an external topology."""
    from deploy_local.py import secrets_mgr as sm

    result = secure_compose(model, root, env)
    excluded = sm._excluded_external_services({
        "database.mode": "external",
        "deployment.mode": plan["mode"],
        "database.external_prebuilt": bool(plan.get("prebuilt")),
    })
    project = project or Path(root).name or "mega2"
    sm._validate_external_volume_ownership(project, result, excluded_services=excluded)
    removed_refs = set()
    surviving_refs = set()
    for svc_name, svc_spec in result["services"].items():
        refs = sm._service_volume_sources(svc_spec)
        if svc_name in excluded:
            removed_refs.update(refs)
        else:
            surviving_refs.update(refs)
    for svc in excluded:
        result["services"].pop(svc, None)
    if "website-db-init" in result["services"]:
        # The official template hardcodes the initial DB in an embedded Node script
        # inside a shell double-quoted `node -e "..."` argument.
        target = plan["business"]["megaui"][1]
        script = validate_website_db_init_command(result, target=target)
        select_old = "datname = 'megaui'"
        create_old = "CREATE DATABASE megaui"
        create_stmt_old = "if (rowCount === 0) await admin.query('CREATE DATABASE megaui');"
        if (
            script.count(select_old) != 1
            or script.count(create_old) != 1
            or script.count(create_stmt_old) != 1
            or "await admin.end();" not in script
        ):
            raise sm.Refusal("INVALID_WEBSITE_DB_INIT_COMMAND")
        megaui_role = plan["business"]["megaui"][0]
        business_roles = sorted({role for role, _ in plan["business"].values()})
        verified_managed = set(plan.get("website_managed_roles") or ())
        managed_roles = sorted(set(business_roles) | verified_managed)
        controls = {
            role for key, role in plan["roles"].items() if key not in plan["business"]
        }
        verified_controls = set(plan.get("website_controls") or ())
        all_owners = (
            ({plan["owner"]} if plan.get("owner") else set())
            | set(plan.get("website_inferred_owners") or ())
        )
        if "website_controls" in plan or "website_managed_roles" in plan:
            control_roles = sorted(
                controls
                | verified_controls
                | (all_owners - set(managed_roles) if "website_controls" not in plan else set())
            )
        else:
            control_roles = sorted(controls | (all_owners - set(managed_roles)))
        if not managed_roles or not control_roles or (set(managed_roles) & set(control_roles)):
            raise sm.Refusal("EXTERNAL_PG_ROLE_OVERLAP")
        configured_roles = set(business_roles) | controls
        owner_only_roles = sorted(
            (all_owners | set(managed_roles) | set(control_roles)) - configured_roles
        )
        raw_owner_logins = plan.get("website_owner_logins")
        if raw_owner_logins is not None and not isinstance(raw_owner_logins, dict):
            raise sm.Refusal("EXTERNAL_PG_CATALOG_UNREADABLE")
        if isinstance(raw_owner_logins, dict) and not (set(raw_owner_logins) <= set(owner_only_roles)):
            raise sm.Refusal("EXTERNAL_PG_ROLE_OVERLAP")
        expected_owner_logins = {}
        for role_name in owner_only_roles:
            if isinstance(raw_owner_logins, dict) and role_name in raw_owner_logins:
                login_flag = raw_owner_logins[role_name]
                if type(login_flag) is not bool:
                    raise sm.Refusal("EXTERNAL_PG_CATALOG_UNREADABLE")
                if login_flag is True and role_name not in managed_roles:
                    raise sm.Refusal("EXTERNAL_PG_ROLE_OVERLAP")
                if login_flag is False and role_name not in control_roles:
                    raise sm.Refusal("EXTERNAL_PG_ROLE_OVERLAP")
                expected_owner_logins[role_name] = login_flag
            else:
                expected_owner_logins[role_name] = role_name in managed_roles
        connect_roles = sorted(set(control_roles) | {megaui_role})
        req_connect = sorted(plan.get("website_controls") or control_roles)
        allow_connect = sorted(
            plan.get("website_allowed_connect")
            or (set(req_connect) | set(managed_roles))
        )
        schema_roles = sorted(
            {megaui_role, plan["roles"]["migrator"]}
            | ({plan["owner"]} if plan.get("owner") else set())
        )
        bootstrap_default_roles = sorted(
            {
                r
                for r in (
                    plan["roles"]["migrator"],
                    plan["roles"]["admin"],
                    plan.get("owner"),
                )
                if r and r != megaui_role
            }
        )
        existing_default_roles = sorted(
            {
                r
                for r in (
                    plan["roles"]["migrator"],
                    plan.get("owner"),
                    *(plan.get("website_inferred_owners") or ()),
                )
                if r and r != megaui_role
            }
        )
        check_managed_roles_sql = (
            "SELECT rolname::text AS role, rolsuper AS is_super, rolcanlogin AS can_login "
            "FROM pg_catalog.pg_roles "
            "WHERE rolname = ANY($1::text[])"
        )
        check_db_sql = (
            "SELECT d.oid::bigint::text AS db_oid, "
            "d.datname::text AS db_name, "
            "pg_catalog.shobj_description(d.oid, 'pg_database')::text AS db_comment, "
            "pg_get_userbyid(d.datdba)::text AS owner, "
            "d.datallowconn AS datallowconn, "
            "EXISTS(SELECT 1 FROM pg_catalog.aclexplode(COALESCE(d.datacl, pg_catalog.acldefault('d', d.datdba))) a "
            "WHERE a.privilege_type='CONNECT' AND a.grantee=0) AS public_connect, "
            "ARRAY(SELECT DISTINCT pg_get_userbyid(a.grantee)::text "
            "FROM pg_catalog.aclexplode(COALESCE(d.datacl, pg_catalog.acldefault('d', d.datdba))) a "
            "WHERE a.privilege_type='CONNECT' AND a.grantee <> 0 ORDER BY 1)::text[] AS direct_connect, "
            "COALESCE((SELECT has_database_privilege(r.oid, d.oid, 'CREATE') "
            "FROM pg_catalog.pg_roles r WHERE r.rolname = $1), false) AS mig_db_create, "
            "COALESCE((SELECT has_database_privilege(r.oid, d.oid, 'CONNECT') "
            "FROM pg_catalog.pg_roles r WHERE r.rolname = $3), false) AS app_db_connect "
            "FROM pg_catalog.pg_database d WHERE d.datname = $2"
        )
        check_schema_sql = (
            "SELECT r AS role, "
            "COALESCE(has_schema_privilege(pr.oid, 'public', 'USAGE'), false) AS has_usage, "
            "COALESCE(has_schema_privilege(pr.oid, 'public', 'CREATE'), false) AS has_create "
            "FROM unnest($1::text[]) AS r "
            "LEFT JOIN pg_catalog.pg_roles pr ON pr.rolname = r"
        )
        check_default_privs_sql = (
            "SELECT pg_get_userbyid(d.defaclrole)::text AS for_role, "
            "d.defaclobjtype::text AS objtype, "
            "ARRAY("
            "SELECT DISTINCT a.privilege_type::text "
            "FROM pg_catalog.aclexplode(d.defaclacl) a "
            "JOIN pg_catalog.pg_roles ar ON ar.rolname = $1 "
            "WHERE a.grantee <> 0 "
            "AND (a.grantee = ar.oid OR pg_has_role(ar.oid, a.grantee, 'USAGE')) "
            "ORDER BY 1"
            ")::text[] AS privs "
            "FROM pg_catalog.pg_default_acl d "
            "JOIN pg_catalog.pg_namespace n ON n.oid = d.defaclnamespace "
            "WHERE n.nspname = 'public' "
            "AND pg_get_userbyid(d.defaclrole)::text = ANY($2::text[]) "
            "AND d.defaclobjtype IN ('r', 'S')"
        )
        check_rel_owners_sql = (
            "SELECT DISTINCT pg_get_userbyid(c.relowner)::text AS owner, "
            "COALESCE(r.rolsuper, true) AS is_super, "
            "COALESCE((SELECT pg_has_role(mr.oid, c.relowner, 'USAGE') "
            "FROM pg_catalog.pg_roles mr WHERE mr.rolname = $1), false) AS has_usage "
            "FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "LEFT JOIN pg_catalog.pg_roles r ON r.oid = c.relowner "
            "WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'"
        )
        raw_web_oid = plan.get("website_db_oid")
        target_db_oid = str(raw_web_oid) if (type(raw_web_oid) is int and raw_web_oid > 0) else None
        bootstrap_tag = f"mega2:website-db-init:{project}:{target}"
        cfg_payload = {
            "db": target,
            "appUser": megaui_role,
            "targetDbOid": target_db_oid,
            "bootstrapTag": bootstrap_tag,
            "managedRoles": managed_roles,
            "businessRoles": business_roles,
            "controlRoles": control_roles,
            "bootstrapAllowedRelOwners": bootstrap_default_roles,
            "existingAllowedRelOwners": existing_default_roles,
            "connectRoles": connect_roles,
            "requiredConnectRoles": req_connect,
            "allowedConnectRoles": allow_connect,
            "schemaRoles": schema_roles,
            "bootstrapDefaultRoles": bootstrap_default_roles,
            "existingDefaultRoles": existing_default_roles,
            "migrator": plan["roles"]["migrator"],
            "owner": plan["roles"]["admin"],
            "creator": plan["roles"]["db_init_admin"],
            "explicitOwner": plan.get("owner"),
            "ownerLogins": expected_owner_logins,
            "expectAbsent": (target in (plan.get("absent_dbs") or ())) if "absent_dbs" in plan else None,
            "checkManagedRolesSql": check_managed_roles_sql,
            "checkDbSql": check_db_sql,
            "checkSchemaSql": check_schema_sql,
            "checkDefaultPrivsSql": check_default_privs_sql,
            "checkRelOwnersSql": check_rel_owners_sql,
        }
        b64 = base64.b64encode(
            json.dumps(cfg_payload, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        bootstrap_block = (
            f"const cfg = JSON.parse(Buffer.from('{b64}', 'base64').toString('utf8'));\n"
            "        const dq = String.fromCharCode(34);\n"
            "        const qi = (s) => dq + String(s).replace(new RegExp(dq, 'g'), dq + dq) + dq;\n"
            "        const sl = (s) => String.fromCharCode(39) + String(s).replace(new RegExp(String.fromCharCode(39), 'g'), String.fromCharCode(39, 39)) + String.fromCharCode(39);\n"
            "        const qdb = qi(cfg.db);\n"
            "        const diffOwner = Boolean(cfg.owner && cfg.owner !== cfg.creator);\n"
            "        const expectedOwner = cfg.owner || cfg.creator;\n"
            "        let adminEnded = false;\n"
            "        const closeAdmin = async () => { if (!adminEnded) { adminEnded = true; await admin.end(); } };\n"
            "        const urlRole = (raw) => {\n"
            "          try {\n"
            "            return decodeURIComponent(new URL(String(raw || '')).username || '');\n"
            "          } catch {\n"
            "            return '';\n"
            "          }\n"
            "        };\n"
            "        const ownerLogins = (cfg.ownerLogins && typeof cfg.ownerLogins === 'object' && !Array.isArray(cfg.ownerLogins)) ? cfg.ownerLogins : null;\n"
            "        const checkNonSuperRoles = async (expectedRoles) => {\n"
            "          if (!Array.isArray(expectedRoles) || expectedRoles.length === 0 || !ownerLogins) return false;\n"
            "          const res = await admin.query(cfg.checkManagedRolesSql, [expectedRoles]);\n"
            "          const rows = res.rows || [];\n"
            "          const names = new Set(rows.map((x) => x && x.role).filter((r) => typeof r === 'string' && r.length > 0));\n"
            "          return (\n"
            "            rows.length === expectedRoles.length\n"
            "            && names.size === expectedRoles.length\n"
            "            && expectedRoles.every((r) => names.has(r))\n"
            "            && rows.every((x) => {\n"
            "              if (!x || x.is_super !== false || typeof x.can_login !== 'boolean') return false;\n"
            "              const expectedLogin = Object.prototype.hasOwnProperty.call(ownerLogins, x.role) ? ownerLogins[x.role] : true;\n"
            "              return typeof expectedLogin === 'boolean' && x.can_login === expectedLogin;\n"
            "            })\n"
            "          );\n"
            "        };\n"
            "        const adminUrlUser = urlRole(process.env.DATABASE_ADMIN_URL);\n"
            "        const migUrlUser = urlRole(process.env.DATABASE_URL);\n"
            "        const managedSet = new Set(Array.isArray(cfg.managedRoles) ? cfg.managedRoles : []);\n"
            "        const businessSet = new Set(Array.isArray(cfg.businessRoles) ? cfg.businessRoles : []);\n"
            "        const controlSet = new Set(Array.isArray(cfg.controlRoles) ? cfg.controlRoles : []);\n"
            "        const distinctRoleSetsOk = Boolean(\n"
            "          managedSet.size > 0 && controlSet.size > 0 && businessSet.size > 0\n"
            "          && ownerLogins !== null\n"
            "          && Object.entries(ownerLogins).every(([r, canLogin]) => (\n"
            "            typeof canLogin === 'boolean'\n"
            "            && !businessSet.has(r)\n"
            "            && (canLogin ? (managedSet.has(r) && !controlSet.has(r)) : (controlSet.has(r) && !managedSet.has(r)))\n"
            "          ))\n"
            "          && [...businessSet].every((r) => managedSet.has(r))\n"
            "          && adminUrlUser === cfg.creator\n"
            "          && migUrlUser === cfg.migrator\n"
            "          && controlSet.has(cfg.creator)\n"
            "          && controlSet.has(cfg.migrator)\n"
            "          && (!cfg.owner || controlSet.has(cfg.owner))\n"
            "          && (!cfg.explicitOwner || ((controlSet.has(cfg.explicitOwner) || managedSet.has(cfg.explicitOwner)) && !businessSet.has(cfg.explicitOwner)))\n"
            "          && ![...managedSet].some((r) => controlSet.has(r))\n"
            "        );\n"
            "        const managedRolesOk = distinctRoleSetsOk && (await checkNonSuperRoles(cfg.managedRoles));\n"
            "        const controlRolesOk = managedRolesOk && (await checkNonSuperRoles(cfg.controlRoles));\n"
            "        if (!managedRolesOk || !controlRolesOk) {\n"
            "          console.error('WEBSITE_DB_UNEXPECTED_STATE');\n"
            "          await closeAdmin();\n"
            "          process.exit(1);\n"
            "        }\n"
            "        if (cfg.expectAbsent === false && rowCount === 0) {\n"
            "          console.error('WEBSITE_DB_MISSING_AFTER_PRECHECK');\n"
            "          await closeAdmin();\n"
            "          process.exit(1);\n"
            "        }\n"
            "        if (rowCount === 0) {\n"
            f'          await admin.query(\'CREATE DATABASE \\"{target}\\"\' + \' WITH ALLOW_CONNECTIONS false\');\n'
            "          if (diffOwner) {\n"
            "            await admin.query('ALTER DATABASE ' + qdb + ' OWNER TO ' + qi(cfg.owner));\n"
            "            await admin.query('SET ROLE ' + qi(cfg.owner));\n"
            "          }\n"
            "          try {\n"
            "            await admin.query('REVOKE CONNECT ON DATABASE ' + qdb + ' FROM PUBLIC');\n"
            "            await admin.query('GRANT CONNECT ON DATABASE ' + qdb + ' TO ' + cfg.connectRoles.map(qi).join(', '));\n"
            "            await admin.query('GRANT CREATE ON DATABASE ' + qdb + ' TO ' + qi(cfg.migrator));\n"
            "            await admin.query('COMMENT ON DATABASE ' + qdb + ' IS ' + sl(cfg.bootstrapTag));\n"
            "            await admin.query('ALTER DATABASE ' + qdb + ' WITH ALLOW_CONNECTIONS true');\n"
            "          } finally {\n"
            "            if (diffOwner) {\n"
            "              await admin.query('RESET ROLE').catch(() => {});\n"
            "            }\n"
            "          }\n"
            "          await closeAdmin();\n"
            "          const u = new URL(process.env.DATABASE_ADMIN_URL);\n"
            "          u.pathname = '/' + encodeURIComponent(cfg.db);\n"
            "          const t = new Client({ connectionString: u.toString() });\n"
            "          await t.connect();\n"
            "          try {\n"
            "            if (diffOwner) {\n"
            "              await t.query('SET ROLE ' + qi(cfg.owner));\n"
            "            }\n"
            "            await t.query('GRANT USAGE, CREATE ON SCHEMA public TO ' + cfg.schemaRoles.map(qi).join(', '));\n"
            "            if (expectedOwner && expectedOwner !== cfg.migrator && expectedOwner !== cfg.appUser) {\n"
            "              await t.query('ALTER DEFAULT PRIVILEGES FOR ROLE ' + qi(expectedOwner) + ' IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO ' + qi(cfg.appUser));\n"
            "              await t.query('ALTER DEFAULT PRIVILEGES FOR ROLE ' + qi(expectedOwner) + ' IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO ' + qi(cfg.appUser));\n"
            "            }\n"
            "          } finally {\n"
            "            if (diffOwner) {\n"
            "              await t.query('RESET ROLE').catch(() => {});\n"
            "            }\n"
            "            await t.end();\n"
            "          }\n"
            "          const m = new Client({ connectionString: process.env.DATABASE_URL });\n"
            "          await m.connect();\n"
            "          try {\n"
            "            await m.query('ALTER DEFAULT PRIVILEGES FOR ROLE ' + qi(cfg.migrator) + ' IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO ' + qi(cfg.appUser));\n"
            "            await m.query('ALTER DEFAULT PRIVILEGES FOR ROLE ' + qi(cfg.migrator) + ' IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO ' + qi(cfg.appUser));\n"
            "            if (cfg.explicitOwner && cfg.explicitOwner !== cfg.migrator && cfg.explicitOwner !== cfg.appUser && cfg.explicitOwner !== expectedOwner) {\n"
            "              await m.query('ALTER DEFAULT PRIVILEGES FOR ROLE ' + qi(cfg.explicitOwner) + ' IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO ' + qi(cfg.appUser));\n"
            "              await m.query('ALTER DEFAULT PRIVILEGES FOR ROLE ' + qi(cfg.explicitOwner) + ' IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO ' + qi(cfg.appUser));\n"
            "            }\n"
            "          } finally {\n"
            "            await m.end();\n"
            "          }\n"
            "        }\n"
            "        let info;\n"
            "        if (rowCount === 0) {\n"
            "          const adminCheck = new Client({ connectionString: process.env.DATABASE_ADMIN_URL });\n"
            "          await adminCheck.connect();\n"
            "          try {\n"
            "            info = await adminCheck.query(cfg.checkDbSql, [cfg.migrator, cfg.db, cfg.appUser]);\n"
            "          } finally {\n"
            "            await adminCheck.end();\n"
            "          }\n"
            "        } else {\n"
            "          try {\n"
            "            info = await admin.query(cfg.checkDbSql, [cfg.migrator, cfg.db, cfg.appUser]);\n"
            "          } finally {\n"
            "            await closeAdmin();\n"
            "          }\n"
            "        }\n"
            "        const row = info.rows && info.rows[0];\n"
            "        const direct = row && Array.isArray(row.direct_connect) ? row.direct_connect : null;\n"
            "        const reqConnect = rowCount === 0 || cfg.expectAbsent === true ? cfg.connectRoles : cfg.requiredConnectRoles;\n"
            "        const allowConnect = rowCount === 0 || cfg.expectAbsent === true ? cfg.connectRoles : cfg.allowedConnectRoles;\n"
            "        const dbIdentityOk = rowCount === 0 || cfg.expectAbsent === true\n"
            "          ? Boolean(row && row.db_name === cfg.db && /^[1-9][0-9]*$/.test(String(row.db_oid || '')) && row.db_comment === cfg.bootstrapTag)\n"
            "          : Boolean(row && row.db_name === cfg.db && /^[1-9][0-9]*$/.test(String(row.db_oid || '')) && cfg.targetDbOid && String(row.db_oid) === String(cfg.targetDbOid));\n"
            "        const connectOk = Boolean(\n"
            "          row && dbIdentityOk && row.datallowconn === true && row.public_connect === false && direct !== null\n"
            "          && row.app_db_connect === true\n"
            "          && reqConnect.every((r) => direct.includes(r))\n"
            "          && direct.every((r) => allowConnect.includes(r))\n"
            "        );\n"
            "        const ownerOk = Boolean(row && row.owner === expectedOwner && row.mig_db_create === true);\n"
            '        let schemaOk = false;\n'
            '        let defaultPrivsOk = false;\n'
            '        let relOwnersOk = false;\n'
            '        if (ownerOk && connectOk) {\n'
            "          const u = new URL(process.env.DATABASE_ADMIN_URL);\n"
            "          u.pathname = '/' + encodeURIComponent(cfg.db);\n"
            "          const t = new Client({ connectionString: u.toString() });\n"
            "          await t.connect();\n"
            "          try {\n"
            "            const sr = await t.query(cfg.checkSchemaSql, [cfg.schemaRoles]);\n"
            "            const byRole = Object.fromEntries((sr.rows || []).map((x) => [x.role, Boolean(x.has_usage && x.has_create)]));\n"
            "            schemaOk = cfg.schemaRoles.every((r) => byRole[r] === true);\n"
            "            const reqDefaultRoles = (rowCount === 0 || cfg.expectAbsent === true) ? cfg.bootstrapDefaultRoles : cfg.existingDefaultRoles;\n"
            "            const dr = await t.query(cfg.checkDefaultPrivsSql, [cfg.appUser, reqDefaultRoles]);\n"
            "            const tablePrivs = Object.create(null);\n"
            "            const seqPrivs = Object.create(null);\n"
            "            for (const item of (dr.rows || [])) {\n"
            "              if (!item || !Array.isArray(item.privs)) continue;\n"
            "              if (item.objtype === 'r') tablePrivs[item.for_role] = (tablePrivs[item.for_role] || []).concat(item.privs);\n"
            "              if (item.objtype === 'S') seqPrivs[item.for_role] = (seqPrivs[item.for_role] || []).concat(item.privs);\n"
            "            }\n"
            "            defaultPrivsOk = reqDefaultRoles.every((role) => {\n"
            "              const tp = tablePrivs[role] || [];\n"
            "              const sp = seqPrivs[role] || [];\n"
            "              return ['SELECT', 'INSERT', 'UPDATE', 'DELETE'].every((p) => tp.includes(p))\n"
            "                && ['USAGE', 'SELECT'].every((p) => sp.includes(p));\n"
            "            });\n"
            "            const allowedRelOwners = (rowCount === 0 || cfg.expectAbsent === true)\n"
            "              ? cfg.bootstrapAllowedRelOwners : cfg.existingAllowedRelOwners;\n"
            "            const ror = await t.query(cfg.checkRelOwnersSql, [cfg.migrator]);\n"
            "            const relOwnerRows = ror.rows || [];\n"
            "            relOwnersOk = Array.isArray(cfg.managedRoles) && cfg.managedRoles.length > 0\n"
            "              && Array.isArray(cfg.businessRoles) && cfg.businessRoles.length > 0\n"
            "              && Array.isArray(allowedRelOwners) && allowedRelOwners.length > 0\n"
            "              && relOwnerRows.every((x) => (\n"
            "                x && typeof x.owner === 'string'\n"
            "                && x.is_super === false\n"
            "                && x.has_usage === true\n"
            "                && !cfg.businessRoles.includes(x.owner)\n"
            "                && allowedRelOwners.includes(x.owner)\n"
            "              ));\n"
            "          } finally {\n"
            "            await t.end();\n"
            "          }\n"
            "        }\n"
            "        if (!ownerOk || !connectOk || !schemaOk || !defaultPrivsOk || !relOwnersOk) {\n"
            "          console.error('WEBSITE_DB_UNEXPECTED_STATE');\n"
            "          await closeAdmin();\n"
            "          process.exit(1);\n"
            "        }"
        )
        script = script.replace(select_old, f"datname = '{target}'", 1)
        script = script.replace("await admin.end();", "if (!adminEnded) await admin.end();", 1)
        script = script.replace(create_stmt_old, bootstrap_block, 1)
        if target != "megaui" and (select_old in script or create_old in script):
            raise sm.Refusal("INVALID_WEBSITE_DB_INIT_COMMAND")
        orig_cmd = result["services"]["website-db-init"].get("command")
        shell_bin = (
            orig_cmd[0]
            if isinstance(orig_cmd, list) and len(orig_cmd) == 3 and orig_cmd[0] in ("/bin/sh", "sh")
            else "/bin/sh"
        )
        result["services"]["website-db-init"]["command"] = [shell_bin, "-ec", script]
    for spec in result["services"].values():
        deps = spec.get("depends_on", {})
        if isinstance(deps, dict):
            for name in excluded:
                deps.pop(name, None)
        elif isinstance(deps, list):
            spec["depends_on"] = [key for key in deps if key not in excluded]
    top_volumes = result.get("volumes")
    if isinstance(top_volumes, dict):
        prune_keys = (removed_refs | {"postgres", "mega2-postgres"}) - surviving_refs
        for name in prune_keys:
            top_volumes.pop(name, None)
    return result


# ---------------------------------------------------------------------------
# DL-08: inject effective Traces/Cedar switches into the mega2 service only.
# ---------------------------------------------------------------------------

_DL08_BASE_BUILD_MODEL = build_model


def dl08_feature_env(state):
    """Effective Traces/Cedar environment; empty when every switch is off."""
    values = state["values"]
    states = state.get("value_states") or {}
    env = {}
    if values.get("traces.enabled"):
        env["MEGA_TRACES__ENABLED"] = "true"
        env["MEGA_TRACES__SERVER_ID"] = str(values["traces.server_id"])
        scope = values.get("traces.scope")
        if scope is not None and str(scope).strip():
            env["MEGA_TRACES__SCOPE"] = str(scope)
    policy = values.get("monorepo.push_policy") or "review"
    if states.get("monorepo.push_policy") == "explicit":
        env["MEGA_MONOREPO__PUSH_POLICY"] = policy
    mode = values.get("cedar.enforcement") or "off"
    if (
        (values.get("deployment.mode") or "megaui") == "megaui"
        and (values.get("access.scope") or "local") == "external"
        and (values.get("database.mode") or "local") != "external"
    ):
        mode = "enforce"
    if mode != "off":
        env["MEGA_CEDAR__ENFORCEMENT"] = mode
        env["MEGA_MONOREPO__PUSH_POLICY"] = policy
    return env


def _dl08_overlay_feature_model(model, state):
    """Attach DL-08 Traces/Cedar mega2 environment onto an images-only model."""
    services = model.get("services") or {}
    if "mega2" not in services:
        return model
    env = dl08_feature_env(state)
    if env:
        services["mega2"].setdefault("environment", {}).update(env)
    return model


def _dl08_read_staged_override_bytes(src_path, *, environ=None):
    """Validate that a staged override path is a regular non-symlink file and read its bytes."""
    src_checked = schema._assert_no_symlink_path(Path(src_path), environ=environ)
    st_src = os.lstat(src_checked)
    if not stat.S_ISREG(st_src.st_mode):
        raise ConfigError("DLWB_OVERRIDE_MISSING", "Staged override source must be a regular file.")
    return src_checked.read_bytes()


def _dl08_verify_locked_state_and_override(checked_target, expected_exists, expected_sha, payload=None, *, environ=None):
    """Verify under lock that saved state bytes match expected SHA and, if given, staged override Traces fields match."""
    from deploy_local.py import config_loader

    exists = config_loader.saved_state_exists(checked_target, environ=environ)
    if exists:
        if payload is not None:
            state_bytes, committed_values = schema._read_saved_bytes_and_values(checked_target, environ=environ)
        else:
            state_bytes = checked_target.read_bytes()
            committed_values = {}
        sha256_hex = hashlib.sha256(state_bytes).hexdigest()
    else:
        committed_values = {}
        sha256_hex = ""
    if exists != expected_exists or sha256_hex != expected_sha:
        raise ConfigError(
            "CONCURRENT_STATE_MODIFICATION",
            "Saved deployment state changed concurrently before publication.",
        )
    if payload is not None:
        _dl08_verify_override_traces_against_state(payload, committed_values)


def _dl08_extract_mega2_env_from_override(text):
    """Extract services.mega2.environment entries from a rendered YAML override."""
    env_map = {}
    services_indent = None
    mega2_indent = None
    env_indent = None
    for raw_line in text.split("\n"):
        raw = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()
        if services_indent is None or indent <= services_indent:
            if indent == 0 and line == "services:":
                services_indent = 0
            else:
                services_indent = None
            mega2_indent = None
            env_indent = None
            continue
        if mega2_indent is None or indent <= mega2_indent:
            mega2_indent = indent if line == "mega2:" else None
            env_indent = None
            continue
        if env_indent is None or indent <= env_indent:
            env_indent = indent if line == "environment:" else None
            continue
        if line.startswith("- "):
            item = line[2:].strip()
            if len(item) >= 2 and item[0] == item[-1] and item[0] in ('"', "'"):
                if item[0] == '"':
                    try:
                        item = str(json.loads(item))
                    except ValueError:
                        item = item[1:-1]
                else:
                    item = item[1:-1].replace("''", "'")
            if "=" in item:
                k, v = item.split("=", 1)
                env_map[k.strip()] = v
            continue
        if ":" in line:
            k, raw_v = line.split(":", 1)
            k = k.strip()
            v = raw_v.strip()
            if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
                try:
                    v = str(json.loads(v))
                except ValueError:
                    v = v[1:-1]
            elif len(v) >= 2 and v[0] == "'" and v[-1] == "'":
                v = v[1:-1].replace("''", "'")
            env_map[k] = v
    return env_map


def _dl08_verify_override_traces_against_state(payload, committed_values):
    """Verify staged override Traces variables match the schema-normalized committed deploy-state values."""
    try:
        payload_text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError("INVALID_CONFIG", "Staged override is not valid UTF-8.") from exc
    mega2_env = _dl08_extract_mega2_env_from_override(payload_text)
    raw_enabled = committed_values.get("traces.enabled")
    enabled = bool(schema.coerce_value("traces.enabled", raw_enabled)) if raw_enabled is not None else False
    if enabled:
        raw_id = committed_values.get("traces.server_id")
        if raw_id is None or raw_id == "":
            raise ConfigError(
                "TRACES_SERVER_ID_REQUIRED",
                "Committed deployment state enables traces without a valid traces.server_id.",
                key="traces.server_id",
            )
        committed_id = str(schema.coerce_value("traces.server_id", raw_id))
        if mega2_env.get("MEGA_TRACES__ENABLED") != "true" or mega2_env.get("MEGA_TRACES__SERVER_ID") != committed_id:
            raise ConfigError(
                "TRACES_OVERRIDE_MISMATCH",
                "Staged override Traces server identity does not match committed deployment state.",
                key="traces.server_id",
            )
        raw_scope = committed_values.get("traces.scope")
        committed_scope = schema.coerce_value("traces.scope", raw_scope) if raw_scope is not None else None
        has_scope = committed_scope is not None and str(committed_scope).strip() != ""
        expected_scope = str(committed_scope).replace("$", "$$") if has_scope else None
        if has_scope:
            if mega2_env.get("MEGA_TRACES__SCOPE") != expected_scope:
                raise ConfigError(
                    "TRACES_OVERRIDE_MISMATCH",
                    "Staged override Traces scope does not match committed deployment state.",
                    key="traces.scope",
                )
        elif "MEGA_TRACES__SCOPE" in mega2_env:
            raise ConfigError(
                "TRACES_OVERRIDE_MISMATCH",
                "Staged override unexpectedly sets MEGA_TRACES__SCOPE when committed traces.scope is unset.",
                key="traces.scope",
            )
    elif any(k in mega2_env for k in ("MEGA_TRACES__ENABLED", "MEGA_TRACES__SERVER_ID", "MEGA_TRACES__SCOPE")):
        raise ConfigError(
            "TRACES_OVERRIDE_MISMATCH",
            "Staged override sets Traces variables when traces.enabled is not true in committed deployment state.",
            key="traces.enabled",
        )


def build_model(state, config=None, include_gateway=None):
    """Base model plus the DL-08 feature environment. No Cedar policy mount."""
    model = _DL08_BASE_BUILD_MODEL(state, config=config, include_gateway=include_gateway)
    env = dl08_feature_env(state)
    services = model.get("services") or {}
    if "mega2" in services:
        if env:
            services["mega2"].setdefault("environment", {}).update(env)
    return model


# ---------------------------------------------------------------------------
# DL-44: inject the validated OCI/artifact/Git switches into mega2.
# ---------------------------------------------------------------------------

_DL44_BASE_BUILD_MODEL = build_model


def dl44_feature_env(state, *, images_only=False):
    """Resolved OCI/artifact/Git environment for the mega2 service."""
    values = state["values"]
    policy = schema.dl44_resolve_git_policy(values, state=state)
    env = {}
    if not images_only or schema._dl44_is_explicit(state, schema.ARTIFACTS_ENABLED):
        env["MEGA_ARTIFACTS__ENABLED"] = "true" if values.get("artifacts.enabled", True) else "false"
    if policy["scope"] != "external":
        if not images_only or policy["anon_explicit"]:
            env["MEGA_GIT__ANONYMOUS_ACCESS"] = (
                "true" if policy["effective_anonymous_access"] else "false"
            )
        if policy["effective_morphology"] == "trunk" and policy["git_push_explicit"]:
            env["MEGA_GIT__PUSH_AUTH"] = str(policy["effective_push_auth"])
    if policy["effective_push_auth"] in ("token", "none"):
        # validate.rs requires ssh_receive_pack=false whenever git.push_auth is set.
        env["MEGA_GIT__SSH_RECEIVE_PACK"] = "false"
    oci_enabled_explicit = schema._dl44_is_explicit(state, schema.OCI_ENABLED)
    oci_chunk_explicit = schema._dl44_is_explicit(state, schema.OCI_CHUNK_BYTES)
    oci_user_tokens_explicit = schema._dl44_is_explicit(state, schema.OCI_ACCEPT_USER_TOKENS)
    if values.get("oci.enabled"):
        if not images_only or oci_enabled_explicit:
            env["MEGA_OCI__ENABLED"] = "true"
        if not images_only or oci_chunk_explicit:
            env["MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES"] = str(int(values["oci.max_upload_chunk_bytes"]))
        if not images_only or oci_user_tokens_explicit:
            env["MEGA_OCI__ACCEPT_USER_TOKENS"] = "true" if values.get("oci.accept_user_tokens") else "false"
    else:
        if not images_only or oci_enabled_explicit:
            env["MEGA_OCI__ENABLED"] = "false"
        if oci_user_tokens_explicit:
            env["MEGA_OCI__ACCEPT_USER_TOKENS"] = "true" if values.get("oci.accept_user_tokens") else "false"
    return env


def build_model(state, config=None, include_gateway=None):
    """Base + DL-08 model plus the DL-44 switch environment for mega2."""
    model = _DL44_BASE_BUILD_MODEL(state, config=config, include_gateway=include_gateway)
    services = model.get("services") or {}
    if "mega2" in services:
        services["mega2"].setdefault("environment", {}).update(dl44_feature_env(state))
    return model


def _wave1d_overlay_feature_model(model, state, explicit_otp_key=None, *, read_only=False):
    """Attach wave1d feature environment onto an images-only model."""
    model = _dl08_overlay_feature_model(model, state)
    services = model.get("services") or {}
    if "mega2" in services:
        services["mega2"].setdefault("environment", {}).update(dl44_feature_env(state, images_only=True))
    if "megaui-next" in services:
        values = state["values"]
        authority = os.path.join(values["deployment.deploy_dir"], "secrets", values["deployment.project_name"])
        key_path = dl28_otp_key_path(authority) if values.get("megaui.feishu.enabled") else None
        megaui_env = dl28_megaui_env(
            state,
            key_path=key_path,
            explicit_otp_key=explicit_otp_key,
            read_only=read_only,
        )
        if megaui_env:
            services["megaui-next"].setdefault("environment", {}).update(megaui_env)
    return model


# ---------------------------------------------------------------------------
# DL-28: MegaUI/Feishu environment for megaui-next only, 0600 OTP key file.
# ---------------------------------------------------------------------------
import base64 as _dl28_base64
from contextlib import contextmanager as _dl28_contextmanager
import secrets as _dl28_secrets

_DL28_ENV_KEYS = (
    ("megaui.site_name", "MEGA_SITE_NAME"),
    ("megaui.admin_emails", "MEGAUI_SYSTEM_ADMIN_EMAILS"),
    ("megaui.auth.mode", "AUTH_MODE"),
    ("megaui.email.enabled", "EMAIL_ENABLED"),
    ("megaui.email_provider", "EMAIL_PROVIDER"),
    ("megaui.email_from", "EMAIL_DEFAULT_FROM"),
    ("megaui.smtp_host", "SMTP_HOST"),
    ("megaui.smtp_port", "SMTP_PORT"),
    ("megaui.smtp_user", "SMTP_USER"),
    ("megaui.smtp_password", "SMTP_PASS"),
    ("megaui.resend_key", "RESEND_API_KEY"),
    ("megaui.oauth.enabled", "OAUTH_ENABLED"),
    ("megaui.google_id", "GOOGLE_CLIENT_ID"),
    ("megaui.google_secret", "GOOGLE_CLIENT_SECRET"),
    ("megaui.github_id", "GITHUB_CLIENT_ID"),
    ("megaui.github_secret", "GITHUB_CLIENT_SECRET"),
    ("megaui.sms.enabled", "SMS_ENABLED"),
    ("megaui.sms.account_id", "SMS_ACCOUNT_ID"),
    ("megaui.sms.auth_token", "SMS_AUTH_TOKEN"),
    ("ai.base_url", "AI_BASE_URL"),
    ("ai.api_key", "AI_API_KEY"),
    ("ai.model", "AI_MODEL"),
)
_DL28_WEB_SECRET_OPTIONS = {
    "GOOGLE_CLIENT_SECRET": "megaui.google_secret",
    "GITHUB_CLIENT_SECRET": "megaui.github_secret",
    "SMTP_PASS": "megaui.smtp_password",
    "RESEND_API_KEY": "megaui.resend_key",
    "AI_API_KEY": "ai.api_key",
    "FEISHU_APP_ID": "megaui.feishu.app_id",
    "FEISHU_APP_SECRET": "megaui.feishu.app_secret",
    "ENTERPRISE_OTP_HMAC_KEY": "megaui.feishu.otp_hmac_key",
    "SMS_AUTH_TOKEN": "megaui.sms.auth_token",
}
_DL28_WEB_SECRET_ENV_KEYS = frozenset(_DL28_WEB_SECRET_OPTIONS)
_DL28_SECRET_ENV = _DL28_WEB_SECRET_ENV_KEYS
_DL28_BASE_BUILD_MODEL = build_model


def _dl28_secrets_mgr():
    try:
        from deploy_local.py import secrets_mgr as sm
        return sm
    except ImportError:
        return None


def _dl28_web_secret_env_keys():
    sm = _dl28_secrets_mgr()
    if sm is not None:
        return frozenset(sm.WEB_SECRETS) | _DL28_WEB_SECRET_ENV_KEYS
    return _DL28_WEB_SECRET_ENV_KEYS


def _dl28_assert_safe_path(target):
    sm = _dl28_secrets_mgr()
    if sm is not None:
        try:
            return sm._assert_safe_path(target)
        except sm.Refusal as exc:
            raise ConfigError(exc.code, "Unsafe path for OTP HMAC key.", schema.FEISHU_OTP_KEY) from None
    return schema._assert_no_symlink_path(target)


def _dl28_private_root(root, create=False):
    sm = _dl28_secrets_mgr()
    if sm is not None:
        try:
            return sm.private_root(root, create=create)
        except sm.Refusal as exc:
            raise ConfigError(exc.code, "Unsafe private directory for OTP HMAC key.", schema.FEISHU_OTP_KEY) from None
    root_path = Path(root)
    schema._assert_no_symlink_path(root_path)
    if root_path.is_symlink() or root_path.parent.is_symlink():
        raise ConfigError("UNSAFE_PROJECT", "Refusing to use a symlinked project directory.", schema.FEISHU_OTP_KEY)
    if create:
        root_path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root_path.exists():
        info = root_path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise ConfigError("UNSAFE_PROJECT", "Refusing to use an unsafe project directory.", schema.FEISHU_OTP_KEY)
        if create:
            root_path.chmod(0o700)


_DL28_PENDING_COMMIT_NAME = ".otp-commit.pending.json"
_DL28_PRIOR_OVERRIDE_BAK_NAME = ".otp-commit.prior-override.bak"
_DL28_OTP_OWNER_NAME = ".otp-key.owner.json"
_DL28_MAX_JOURNAL_BYTES = 1048576
_DL28_MAX_PRIOR_OVERRIDE_BYTES = 4 * 1024 * 1024


def _dl28_valid_otp_owner_doc(doc):
    """Return True if doc is a valid v1 OTP key owner metadata object."""
    if not isinstance(doc, dict) or doc.get("version") != 1:
        return False
    writer_id = doc.get("writer_id")
    key_sha = doc.get("key_sha256")
    return (
        isinstance(writer_id, str)
        and bool(writer_id)
        and isinstance(key_sha, str)
        and bool(re.fullmatch(r"[0-9a-f]{64}", key_sha))
    )


def _dl28_read_otp_owner(priv_dir):
    """Read OTP key owner metadata if present under priv_dir."""
    owner_path = Path(priv_dir) / _DL28_OTP_OWNER_NAME
    if not (owner_path.exists() or owner_path.is_symlink()):
        return None
    _, handle = _dl28_open_regular(owner_path, max_bytes=_DL28_MAX_JOURNAL_BYTES)
    try:
        with handle:
            doc = json.loads(handle.read())
    except (ValueError, UnicodeDecodeError) as exc:
        raise ConfigError(
            "OTP_COMMIT_RECOVERY_FAILED",
            "Invalid OTP key owner metadata.",
            schema.FEISHU_OTP_KEY,
        ) from exc
    if not _dl28_valid_otp_owner_doc(doc):
        raise ConfigError(
            "OTP_COMMIT_RECOVERY_FAILED",
            "Invalid OTP key owner metadata.",
            schema.FEISHU_OTP_KEY,
        )
    return doc


def _dl28_write_otp_owner(priv_dir, *, writer_id, key_sha256):
    """Atomically record which writer/publication ID owns the live OTP key."""
    owner_path = Path(priv_dir) / _DL28_OTP_OWNER_NAME
    payload = json.dumps(
        {"version": 1, "writer_id": str(writer_id), "key_sha256": str(key_sha256)},
        sort_keys=True,
    ).encode("utf-8")
    _dl28_write_bytes_atomic(owner_path, payload, 0o600, prefix=".owner-")


def _dl28_assert_pending_recovery_owner(
    priv_dir,
    record,
    *,
    live_key_exists,
    live_key_sha,
    key_matches_before,
    key_matches_after,
):
    """Refuse pending OTP recovery when a newer writer owns the live key.

    The caller must already hold the OTP lock. Matching key bytes are not
    enough: a later writer may have rewritten the same digest. An already
    restored prior state is accepted only for the exact prior owner.
    """
    writer_id = record.get("writer_id")
    if not writer_id:
        return
    priv_path = Path(priv_dir)
    lock_key = os.path.realpath(os.path.abspath(os.fspath(priv_path)))
    if lock_key not in _dl28_held_otp_locks():
        raise ConfigError(
            "OTP_COMMIT_RECOVERY_FAILED",
            "Pending OTP commit recovery requires the OTP lock.",
            schema.FEISHU_OTP_KEY,
        )
    prior_owner = record.get("prior_owner")
    cur_owner = _dl28_read_otp_owner(priv_path)
    expected_post_sha = record.get("expected_new_key_sha256")
    # A rotation that stopped after the owner write but before the key replace
    # (or after the prior key was restored but before its owner was restored)
    # leaves the prior bytes live while the owner already names the post digest.
    interrupted_owner_transition = bool(
        isinstance(cur_owner, dict)
        and cur_owner.get("writer_id") == writer_id
        and isinstance(expected_post_sha, str)
        and cur_owner.get("key_sha256") == expected_post_sha
        and key_matches_before
        and not key_matches_after
    )
    if (
        cur_owner is not None
        and live_key_exists
        and cur_owner.get("key_sha256") != live_key_sha
        and not interrupted_owner_transition
    ):
        raise ConfigError(
            "OTP_GENERATION_MISMATCH",
            "OTP key owner digest does not match the live key; refusing pending commit recovery.",
            schema.FEISHU_OTP_KEY,
        )
    cur_is_journal = bool(
        isinstance(cur_owner, dict)
        and cur_owner.get("writer_id") == writer_id
        and (
            (live_key_exists and cur_owner.get("key_sha256") == live_key_sha)
            or (not live_key_exists)
            or interrupted_owner_transition
        )
    )
    if prior_owner is None:
        cur_is_prior = cur_owner is None
    else:
        cur_is_prior = bool(
            isinstance(cur_owner, dict)
            and isinstance(prior_owner, dict)
            and cur_owner.get("writer_id") == prior_owner.get("writer_id")
            and cur_owner.get("key_sha256") == prior_owner.get("key_sha256")
        )
    if key_matches_after and not key_matches_before:
        allowed = cur_is_journal
    elif key_matches_before and not key_matches_after:
        allowed = cur_is_prior or cur_is_journal
    elif key_matches_before and key_matches_after:
        allowed = cur_is_journal or cur_is_prior
    else:
        allowed = False
    if not allowed:
        raise ConfigError(
            "OTP_GENERATION_MISMATCH",
            "OTP key is owned by another writer; refusing pending commit recovery.",
            schema.FEISHU_OTP_KEY,
        )


def _dl28_restore_otp_owner(priv_dir, prior_owner, *, expected_writer_id=None):
    """Restore or unlink OTP key owner metadata if still owned by expected_writer_id."""
    priv_path = Path(priv_dir)
    if not (priv_path.exists() or priv_path.is_symlink()):
        return
    if expected_writer_id is not None:
        cur = _dl28_read_otp_owner(priv_path)
        if not isinstance(cur, dict) or cur.get("writer_id") != expected_writer_id:
            return
    owner_path = priv_path / _DL28_OTP_OWNER_NAME
    if prior_owner is None:
        if owner_path.exists() or owner_path.is_symlink():
            owner_path.unlink(missing_ok=True)
            _dl28_fsync_dir(priv_path)
    elif _dl28_valid_otp_owner_doc(prior_owner):
        _dl28_write_otp_owner(
            priv_path,
            writer_id=prior_owner["writer_id"],
            key_sha256=prior_owner["key_sha256"],
        )


def _dl28_inherited_install_lock_held(auth_root):
    """Return True if DL28_INSTALL_LOCK_FD is an inherited open LOCK_EX fd on auth_root/install.lock."""
    raw_fd = os.environ.get("DL28_INSTALL_LOCK_FD", "")
    if not raw_fd or not raw_fd.isascii() or not raw_fd.isdigit():
        return False
    fd = int(raw_fd)
    if fd < 3:
        return False
    lock_path = Path(auth_root) / "install.lock"
    _dl28_assert_safe_path(lock_path)
    if not os.path.lexists(lock_path):
        return False
    try:
        path_st = lock_path.lstat()
        fd_st = os.fstat(fd)
    except OSError:
        return False
    if (
        not stat.S_ISREG(path_st.st_mode)
        or path_st.st_uid != os.getuid()
        or not stat.S_ISREG(fd_st.st_mode)
        or not os.path.samestat(fd_st, path_st)
    ):
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@_dl28_contextmanager
def _dl28_install_lock_for_publication(auth_root):
    """Acquire install.lock unless inherited from wizard parent; block only for same-process threads."""
    sm = _dl28_secrets_mgr()
    if sm is None:
        yield False
        return
    if _dl28_inherited_install_lock_held(auth_root):
        yield True
        return
    non_blocking = not sm._is_install_lock_held_by_other_thread(auth_root)
    try:
        with sm._install_lock(auth_root, create=False, non_blocking=non_blocking) as inst_held:
            yield bool(inst_held)
    except BlockingIOError as exc:
        raise ConfigError(
            "OTP_GENERATION_MISMATCH",
            "External publication is currently active.",
            schema.FEISHU_OTP_KEY,
        ) from exc
    except sm.Refusal as exc:
        raise ConfigError(exc.code, getattr(exc, "message", None), getattr(exc, "key", None)) from exc


def _dl28_resolve_outstanding_publication_only(auth_root):
    """Validate/reconcile outstanding external PUBLISH_TX when private/ does not exist."""
    sm = _dl28_secrets_mgr()
    auth_path = Path(auth_root)
    if sm is None or not (auth_path.exists() or auth_path.is_symlink()):
        return
    if not os.path.lexists(auth_path / sm.PUBLISH_TX):
        return
    try:
        with _dl28_install_lock_for_publication(auth_path) as inst_held:
            sm._reconcile_interrupted_publication(
                auth_path,
                auth_path / "deploy-local.compose.yml",
                otp_lock_held=False,
                install_lock_held=bool(inst_held),
            )
    except sm.Refusal as exc:
        raise ConfigError(exc.code, getattr(exc, "message", None), getattr(exc, "key", None)) from exc


def _dl28_resolve_outstanding_publication(priv_dir, *, install_lock_held=False):
    """Resolve any interrupted external publication before mutating OTP state under lock."""
    sm = _dl28_secrets_mgr()
    if sm is None:
        return
    auth_root = Path(priv_dir).parent
    if not os.path.lexists(auth_root / sm.PUBLISH_TX):
        return
    try:
        if install_lock_held:
            sm._reconcile_interrupted_publication(
                auth_root,
                auth_root / "deploy-local.compose.yml",
                otp_lock_held=True,
                install_lock_held=True,
            )
        else:
            with sm._install_lock(auth_root, create=False, non_blocking=True) as inst_held:
                sm._reconcile_interrupted_publication(
                    auth_root,
                    auth_root / "deploy-local.compose.yml",
                    otp_lock_held=True,
                    install_lock_held=bool(inst_held),
                )
    except BlockingIOError as exc:
        raise ConfigError(
            "OTP_GENERATION_MISMATCH",
            "External publication is currently active.",
            schema.FEISHU_OTP_KEY,
        ) from exc
    except sm.Refusal as exc:
        raise ConfigError(exc.code, getattr(exc, "message", None), getattr(exc, "key", None)) from exc


def _dl28_open_regular(target, *, max_bytes=None, binary=False):
    sm = _dl28_secrets_mgr()
    if sm is not None and max_bytes is None and not binary:
        try:
            return sm._open_regular(target)
        except sm.Refusal as exc:
            raise ConfigError(exc.code, "Invalid existing OTP HMAC key file.", schema.FEISHU_OTP_KEY) from None
    path = Path(target)
    _dl28_assert_safe_path(path)
    limit = _DL28_MAX_JOURNAL_BYTES if max_bytes is None else max_bytes
    try:
        info = path.lstat()
    except OSError as exc:
        raise ConfigError("UNSAFE_CREDENTIAL_FILE", "Invalid existing OTP HMAC key file.", schema.FEISHU_OTP_KEY) from exc
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size > limit):
        raise ConfigError("UNSAFE_CREDENTIAL_FILE", "Invalid existing OTP HMAC key file.", schema.FEISHU_OTP_KEY)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ConfigError("UNSAFE_CREDENTIAL_FILE", "Invalid existing OTP HMAC key file.", schema.FEISHU_OTP_KEY) from exc
    fd_owned = False
    try:
        current = os.fstat(fd)
        if not stat.S_ISREG(current.st_mode) or not os.path.samestat(info, current) or current.st_size > limit:
            raise ConfigError("CREDENTIAL_CHANGED", "OTP HMAC key file changed while opening.", schema.FEISHU_OTP_KEY)
        handle = os.fdopen(fd, "rb") if binary else os.fdopen(fd, encoding="utf-8")
        fd_owned = True
    except BaseException:
        if not fd_owned:
            os.close(fd)
        raise
    return info, handle


def _dl28_generate_otp_key():
    return _dl28_base64.urlsafe_b64encode(_dl28_secrets.token_bytes(32)).decode("ascii").rstrip("=")


def dl28_otp_key_path(authority_root):
    """The 0600 OTP HMAC key file inside the project authority root."""
    return Path(authority_root) / "private" / "ENTERPRISE_OTP_HMAC_KEY"


def _dl28_read_existing_otp_key(target):
    _dl28_assert_safe_path(target)
    _, handle = _dl28_open_regular(target)
    with handle:
        existing = handle.read().strip()
    return schema._dl28_assert_otp_key(existing)


def _dl28_fsync_dir(directory):
    dir_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _dl28_write_bytes_atomic(target, payload, mode, *, prefix=".tmp-"):
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + prefix, dir=target.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
        _dl28_fsync_dir(target.parent)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def _dl28_restore_bytes_atomic(target, payload, mode):
    _dl28_write_bytes_atomic(target, payload, mode, prefix=".rollback-")


def _dl28_file_sha256(path):
    if not path.exists() or path.is_symlink():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _dl28_restore_target(target, prior_exists, prior_bytes, mode):
    if prior_exists:
        _dl28_restore_bytes_atomic(target, prior_bytes, mode)
    else:
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        _dl28_fsync_dir(target.parent)


def _dl28_verify_restored(target, prior_exists, prior_sha256, *, expected_mode=0o600):
    if not prior_exists:
        if target.exists() or target.is_symlink():
            raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", f"Failed to remove uncommitted {target.name}.", schema.FEISHU_OTP_KEY)
        return
    if not target.exists() or target.is_symlink():
        raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", f"Failed to restore {target.name}.", schema.FEISHU_OTP_KEY)
    if _dl28_file_sha256(target) != prior_sha256:
        raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", f"Restored {target.name} digest mismatch.", schema.FEISHU_OTP_KEY)
    if stat.S_IMODE(target.lstat().st_mode) != expected_mode:
        os.chmod(target, expected_mode)
        _dl28_fsync_dir(target.parent)


def _dl28_pending_payload(
    *,
    phase,
    key_path,
    dest_path,
    tmp_key_name,
    tmp_dest_name,
    expected_new_key_sha256,
    expected_new_override_sha256,
    prior_key,
    prior_dest_exists,
    prior_dest_sha256,
    prior_dest_size,
    prior_dest_mode=0o600,
    prior_dest_backup_name=None,
    dest_ephemeral=False,
    meta_path=None,
    expected_meta_sha256=None,
    writer_id=None,
    prior_owner=None,
):
    doc = {
        "version": 1,
        "phase": phase,
        "key_path": str(key_path),
        "dest_path": str(dest_path),
        "dest_ephemeral": bool(dest_ephemeral),
        "tmp_key_name": tmp_key_name,
        "tmp_dest_name": tmp_dest_name,
        "expected_new_key_sha256": expected_new_key_sha256,
        "expected_new_override_sha256": expected_new_override_sha256,
        "prior_key_exists": prior_key is not None,
        "prior_key_b64": _dl28_base64.b64encode(prior_key).decode("ascii") if prior_key is not None else None,
        "prior_key_sha256": hashlib.sha256(prior_key).hexdigest() if prior_key is not None else None,
        "prior_dest_exists": bool(prior_dest_exists),
        "prior_dest_backup_name": prior_dest_backup_name if prior_dest_exists else None,
        "prior_dest_size": int(prior_dest_size) if prior_dest_exists else 0,
        "prior_dest_sha256": prior_dest_sha256 if prior_dest_exists else None,
        "prior_dest_mode": int(prior_dest_mode) if prior_dest_exists else None,
    }
    if meta_path is not None:
        doc["meta_path"] = str(meta_path)
        doc["expected_meta_sha256"] = expected_meta_sha256
    if writer_id is not None:
        doc["writer_id"] = str(writer_id)
        doc["prior_owner"] = prior_owner
    return json.dumps(doc, sort_keys=True).encode("utf-8")


def _dl28_recover_pending_commit(private_dir):
    """Recover an interrupted two-file OTP + override swap under the OTP lock."""
    safe_priv = _dl28_assert_safe_path(private_dir)
    priv_path = safe_priv.resolve()
    pending_path = priv_path / _DL28_PENDING_COMMIT_NAME
    if not pending_path.exists() and not pending_path.is_symlink():
        return
    _dl28_private_root(priv_path.parent, create=False)
    _dl28_private_root(priv_path, create=False)
    _dl28_assert_safe_path(pending_path)
    expected_key_path = _dl28_assert_safe_path(priv_path / "ENTERPRISE_OTP_HMAC_KEY").resolve()
    _, handle = _dl28_open_regular(pending_path, max_bytes=_DL28_MAX_JOURNAL_BYTES)
    with handle:
        record = json.loads(handle.read())
    if not isinstance(record, dict):
        raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Invalid pending OTP commit journal.", schema.FEISHU_OTP_KEY)
    phase = record.get("phase")
    if phase not in ("committing", "rolling_back"):
        raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Invalid phase in pending OTP commit journal.", schema.FEISHU_OTP_KEY)
    key_raw = record.get("key_path")
    dest_raw = record.get("dest_path")
    exp_key_sha = record.get("expected_new_key_sha256")
    exp_dest_sha = record.get("expected_new_override_sha256")
    prior_key_exists = record.get("prior_key_exists")
    prior_dest_exists = record.get("prior_dest_exists")
    dest_ephemeral = bool(record.get("dest_ephemeral", False))
    if (
        not isinstance(key_raw, str)
        or not isinstance(dest_raw, str)
        or not isinstance(exp_key_sha, str)
        or not isinstance(exp_dest_sha, str)
        or not isinstance(prior_key_exists, bool)
        or not isinstance(prior_dest_exists, bool)
    ):
        raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Incomplete pending OTP commit journal.", schema.FEISHU_OTP_KEY)
    rec_key_path = Path(key_raw)
    rec_dest_path = Path(dest_raw)
    if not rec_key_path.is_absolute() or not rec_dest_path.is_absolute():
        raise ConfigError(
            "OTP_COMMIT_RECOVERY_FAILED",
            "Pending OTP commit journal contains ambiguous relative paths.",
            schema.FEISHU_OTP_KEY,
        )
    rec_key_path = _dl28_assert_safe_path(rec_key_path).resolve()
    if rec_key_path != expected_key_path:
        raise ConfigError(
            "OTP_COMMIT_RECOVERY_FAILED",
            "Pending OTP commit journal key_path does not match locked private directory.",
            schema.FEISHU_OTP_KEY,
        )
    rec_dest_path = assert_writable_output(rec_dest_path)
    _dl28_assert_safe_path(rec_dest_path)
    rec_meta_raw = record.get("meta_path")
    exp_meta_sha = record.get("expected_meta_sha256")
    rec_meta_path = None
    if rec_meta_raw is not None:
        if not isinstance(rec_meta_raw, str) or not Path(rec_meta_raw).is_absolute() or not isinstance(exp_meta_sha, str):
            raise ConfigError(
                "OTP_COMMIT_RECOVERY_FAILED",
                "Pending OTP commit journal contains invalid metadata path.",
                schema.FEISHU_OTP_KEY,
            )
        rec_meta_path = assert_writable_output(rec_meta_raw)
        _dl28_assert_safe_path(rec_meta_path)
    _dl28_check_path_collisions(rec_dest_path, rec_meta_path, rec_key_path)

    def _validate_journal_tmp(raw_tmp, target_path, *, allow_missing_parent=False):
        if raw_tmp is None:
            return None
        if not isinstance(raw_tmp, str) or not Path(raw_tmp).is_absolute():
            raise ConfigError(
                "OTP_COMMIT_RECOVERY_FAILED",
                "Pending OTP commit journal contains ambiguous relative temporary paths.",
                schema.FEISHU_OTP_KEY,
            )
        tmp_path = _dl28_assert_safe_path(raw_tmp).resolve()
        if tmp_path.parent != target_path.parent or not tmp_path.name.startswith(target_path.name + ".tmp-"):
            raise ConfigError(
                "OTP_COMMIT_RECOVERY_FAILED",
                "Pending OTP commit journal temporary path does not match target directory.",
                schema.FEISHU_OTP_KEY,
            )
        parent = tmp_path.parent
        if parent.exists() or parent.is_symlink():
            if parent.is_symlink():
                raise ConfigError(
                    "UNSAFE_PATH",
                    "Refusing temporary cleanup through a symlink parent.",
                    schema.FEISHU_OTP_KEY,
                )
            p_info = parent.lstat()
            if not stat.S_ISDIR(p_info.st_mode) or p_info.st_uid != os.getuid():
                raise ConfigError(
                    "OTP_COMMIT_RECOVERY_FAILED",
                    "Pending OTP commit journal temporary parent has unexpected ownership.",
                    schema.FEISHU_OTP_KEY,
                )
            if tmp_path.exists() or tmp_path.is_symlink():
                t_info = tmp_path.lstat()
                if not stat.S_ISREG(t_info.st_mode) or t_info.st_uid != os.getuid():
                    raise ConfigError(
                        "OTP_COMMIT_RECOVERY_FAILED",
                        "Pending OTP commit journal temporary file has unexpected type or ownership.",
                        schema.FEISHU_OTP_KEY,
                    )
        elif not allow_missing_parent:
            raise ConfigError(
                "OTP_COMMIT_RECOVERY_FAILED",
                "Pending OTP commit journal temporary parent directory is missing.",
                schema.FEISHU_OTP_KEY,
            )
        return tmp_path

    validated_tmp_key = _validate_journal_tmp(record.get("tmp_key_name"), rec_key_path, allow_missing_parent=False)
    validated_tmp_dest = _validate_journal_tmp(record.get("tmp_dest_name"), rec_dest_path, allow_missing_parent=True)
    prior_key_bytes = None
    prior_key_sha = record.get("prior_key_sha256")
    if prior_key_exists:
        b64 = record.get("prior_key_b64")
        if not isinstance(b64, str) or not isinstance(prior_key_sha, str):
            raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Missing prior key backup in pending journal.", schema.FEISHU_OTP_KEY)
        prior_key_bytes = _dl28_base64.b64decode(b64.encode("ascii"))
        if hashlib.sha256(prior_key_bytes).hexdigest() != prior_key_sha:
            raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Prior key backup digest mismatch in pending journal.", schema.FEISHU_OTP_KEY)
    prior_dest_bytes = None
    prior_dest_sha = record.get("prior_dest_sha256")
    prior_dest_bak_name = record.get("prior_dest_backup_name")
    raw_prior_dest_mode = record.get("prior_dest_mode")
    prior_dest_mode = 0o600
    if prior_dest_exists:
        if (
            type(raw_prior_dest_mode) is not int
            or raw_prior_dest_mode < 0
            or raw_prior_dest_mode > 0o7777
            or stat.S_IMODE(raw_prior_dest_mode) != raw_prior_dest_mode
        ):
            raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Invalid prior override mode in pending journal.", schema.FEISHU_OTP_KEY)
        prior_dest_mode = raw_prior_dest_mode
        if prior_dest_bak_name is not None:
            prior_dest_size = record.get("prior_dest_size")
            if (
                prior_dest_bak_name != _DL28_PRIOR_OVERRIDE_BAK_NAME
                or not isinstance(prior_dest_sha, str)
                or not isinstance(prior_dest_size, int)
                or prior_dest_size < 0
                or prior_dest_size > _DL28_MAX_PRIOR_OVERRIDE_BYTES
            ):
                raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Invalid prior override backup metadata in pending journal.", schema.FEISHU_OTP_KEY)
            bak_file = priv_path / prior_dest_bak_name
            _, bak_handle = _dl28_open_regular(bak_file, max_bytes=_DL28_MAX_PRIOR_OVERRIDE_BYTES, binary=True)
            with bak_handle:
                prior_dest_bytes = bak_handle.read()
            if len(prior_dest_bytes) != prior_dest_size or hashlib.sha256(prior_dest_bytes).hexdigest() != prior_dest_sha:
                raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Prior override backup digest mismatch in pending journal.", schema.FEISHU_OTP_KEY)
        else:
            b64 = record.get("prior_dest_b64")
            if not isinstance(b64, str) or not isinstance(prior_dest_sha, str):
                raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Missing prior override backup in pending journal.", schema.FEISHU_OTP_KEY)
            prior_dest_bytes = _dl28_base64.b64decode(b64.encode("ascii"))
            if hashlib.sha256(prior_dest_bytes).hexdigest() != prior_dest_sha:
                raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Prior override backup digest mismatch in pending journal.", schema.FEISHU_OTP_KEY)
    elif raw_prior_dest_mode is not None:
        raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Unexpected prior override mode in pending journal.", schema.FEISHU_OTP_KEY)

    live_key_exists = rec_key_path.exists() or rec_key_path.is_symlink()
    live_key_sha = None
    if live_key_exists:
        _, key_handle = _dl28_open_regular(rec_key_path, binary=True)
        with key_handle:
            live_key_sha = hashlib.sha256(key_handle.read()).hexdigest()
    key_matches_before = (
        (not live_key_exists)
        if not prior_key_exists
        else (live_key_exists and live_key_sha == prior_key_sha)
    )
    key_matches_after = live_key_exists and live_key_sha == exp_key_sha
    key_valid = key_matches_before or key_matches_after

    dest_parent_exists = rec_dest_path.parent.exists()
    if dest_parent_exists or rec_dest_path.parent.is_symlink():
        if rec_dest_path.parent.is_symlink():
            raise ConfigError("UNSAFE_PATH", "Refusing recovery into a symlink destination directory.", schema.FEISHU_OTP_KEY)
        dp_info = rec_dest_path.parent.lstat()
        if not stat.S_ISDIR(dp_info.st_mode) or dp_info.st_uid != os.getuid():
            raise ConfigError(
                "OTP_COMMIT_RECOVERY_FAILED",
                "Pending OTP commit journal destination parent has unexpected ownership.",
                schema.FEISHU_OTP_KEY,
            )
    live_dest_exists = rec_dest_path.exists() or rec_dest_path.is_symlink()
    live_dest_sha = None
    if not dest_parent_exists:
        if live_dest_exists:
            raise ConfigError(
                "OTP_COMMIT_RECOVERY_FAILED",
                f"Unexpected {rec_dest_path.name} without parent directory.",
                schema.FEISHU_OTP_KEY,
            )
        if not dest_ephemeral and prior_dest_exists:
            raise ConfigError(
                "OTP_COMMIT_RECOVERY_FAILED",
                f"Durable destination directory is missing during OTP commit recovery: {rec_dest_path.parent}",
                schema.FEISHU_OTP_KEY,
            )
        dest_matches_before = not prior_dest_exists
        dest_matches_after = False
        dest_valid = True
    else:
        if live_dest_exists:
            _, dest_handle = _dl28_open_regular(
                rec_dest_path,
                max_bytes=max(_DL28_MAX_PRIOR_OVERRIDE_BYTES, 8 * 1024 * 1024),
                binary=True,
            )
            with dest_handle:
                live_dest_sha = hashlib.sha256(dest_handle.read()).hexdigest()
        dest_matches_before = (
            (not live_dest_exists)
            if not prior_dest_exists
            else (live_dest_exists and live_dest_sha == prior_dest_sha)
        )
        dest_matches_after = live_dest_exists and live_dest_sha == exp_dest_sha
        dest_valid = dest_matches_before or dest_matches_after

    meta_committed = True
    if rec_meta_path is not None:
        meta_committed = (
            rec_meta_path.is_file()
            and not rec_meta_path.is_symlink()
            and _dl28_file_sha256(rec_meta_path) == exp_meta_sha
        )
    both_committed = (
        phase == "committing"
        and key_matches_after
        and dest_matches_after
        and meta_committed
    )
    if not both_committed and not (key_valid and dest_valid):
        raise ConfigError(
            "OTP_GENERATION_MISMATCH",
            "Live OTP key or override changed concurrently; refusing pending commit recovery.",
            schema.FEISHU_OTP_KEY,
        )
    # Writer identity is required on the matching-output branch too. A later
    # writer can leave the expected bytes in place and must not be cleaned up.
    _dl28_assert_pending_recovery_owner(
        priv_path,
        record,
        live_key_exists=live_key_exists,
        live_key_sha=live_key_sha,
        key_matches_before=key_matches_before,
        key_matches_after=key_matches_after,
    )
    if both_committed:
        if live_key_exists:
            committed_key_mode = stat.S_IMODE(rec_key_path.lstat().st_mode)
            if committed_key_mode != 0o600:
                raise ConfigError(
                    "OTP_COMMIT_RECOVERY_FAILED",
                    "Committed OTP key mode is not 0600; refusing pending cleanup.",
                    schema.FEISHU_OTP_KEY,
                )
        _dl28_fsync_dir(rec_key_path.parent)
        if rec_dest_path.parent != rec_key_path.parent and rec_dest_path.parent.exists():
            _dl28_fsync_dir(rec_dest_path.parent)
    else:
        if phase != "rolling_back":
            rb_record = dict(record)
            rb_record["phase"] = "rolling_back"
            _dl28_write_bytes_atomic(pending_path, json.dumps(rb_record, sort_keys=True).encode("utf-8"), 0o600)
        _dl28_restore_target(rec_key_path, prior_key_exists, prior_key_bytes, 0o600)
        _dl28_verify_restored(rec_key_path, prior_key_exists, prior_key_sha)
        if dest_parent_exists:
            _dl28_restore_target(rec_dest_path, prior_dest_exists, prior_dest_bytes, prior_dest_mode)
            _dl28_verify_restored(
                rec_dest_path,
                prior_dest_exists,
                prior_dest_sha,
                expected_mode=prior_dest_mode,
            )
        if record.get("writer_id"):
            _dl28_restore_otp_owner(
                priv_path,
                record.get("prior_owner"),
                expected_writer_id=record.get("writer_id"),
            )
    for leftover in (validated_tmp_key, validated_tmp_dest):
        if leftover is not None and leftover.parent.exists():
            try:
                os.unlink(leftover)
            except (FileNotFoundError, NotADirectoryError):
                pass
    pending_path.unlink(missing_ok=True)
    _dl28_fsync_dir(priv_path)
    (priv_path / _DL28_PRIOR_OVERRIDE_BAK_NAME).unlink(missing_ok=True)
    _dl28_fsync_dir(priv_path)


_DL28_OTP_LOCK_TLS = threading.local()


def _dl28_held_otp_locks():
    held = getattr(_DL28_OTP_LOCK_TLS, "dirs", None)
    if held is None:
        held = set()
        _DL28_OTP_LOCK_TLS.dirs = held
    return held


@_dl28_contextmanager
def _dl28_otp_lock(private_dir, *, create=True):
    private_path = Path(private_dir)
    _dl28_private_root(private_path.parent, create=create)
    _dl28_private_root(private_path, create=create)
    if not create and not os.access(private_path, os.W_OK):
        raise ConfigError(
            "OTP_COMMIT_RECOVERY_FAILED",
            "Pending OTP commit journal cannot be recovered in a read-only directory.",
            schema.FEISHU_OTP_KEY,
        )
    lock_key = os.path.realpath(os.path.abspath(os.fspath(private_path)))
    held = _dl28_held_otp_locks()
    if lock_key in held:
        raise ConfigError(
            "OTP_GENERATION_MISMATCH",
            "Concurrent OTP/publication operation already active in this thread.",
            schema.FEISHU_OTP_KEY,
        )
    lock_path = private_path / ".otp-key.lock"
    _dl28_assert_safe_path(lock_path)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        held.add(lock_key)
        try:
            yield
        finally:
            held.discard(lock_key)


@_dl28_contextmanager
def _dl28_publication_lock(private_dir, *, create_otp=True):
    """Acquire install.lock (when external PUBLISH_TX is present) then .otp-key.lock in strict order."""
    priv_path = Path(private_dir)
    auth_root = priv_path.parent
    sm = _dl28_secrets_mgr()
    has_pub_tx = bool(
        sm is not None
        and (auth_root.exists() or auth_root.is_symlink())
        and os.path.lexists(auth_root / sm.PUBLISH_TX)
    )
    if has_pub_tx:
        with _dl28_install_lock_for_publication(auth_root) as inst_held:
            with _dl28_otp_lock(priv_path, create=create_otp):
                yield bool(inst_held)
    else:
        with _dl28_otp_lock(priv_path, create=create_otp):
            yield False


def _dl28_select_otp_key(*, existing_key=None, provided=None, key_provenance=None):
    """Select effective OTP key: live file beats default/saved provenance; explicit input rotates."""
    if existing_key is not None:
        existing_key = schema._dl28_assert_otp_key(existing_key)
    if provided not in (None, ""):
        provided = schema._dl28_assert_otp_key(provided)
    if existing_key is not None and key_provenance in (None, "default", "saved"):
        return existing_key
    if provided not in (None, ""):
        return provided
    # Retain existing_key if explicit provenance supplied an empty value; otherwise generate a new key.
    return existing_key or _dl28_generate_otp_key()


def _dl28_check_pending_commit_read_only(private_dir):
    """Refuse pending or malformed OTP commit journal during read-only preview without locking or writing."""
    priv_path = Path(private_dir)
    if not (priv_path.exists() or priv_path.is_symlink()):
        if priv_path.parent.exists() or priv_path.parent.is_symlink():
            _dl28_private_root(priv_path.parent, create=False)
        return
    _dl28_private_root(priv_path.parent, create=False)
    _dl28_private_root(priv_path, create=False)
    pending_path = priv_path / _DL28_PENDING_COMMIT_NAME
    if pending_path.exists() or pending_path.is_symlink():
        raise ConfigError(
            "OTP_COMMIT_RECOVERY_FAILED",
            "Pending OTP commit journal cannot be recovered during read-only preview.",
            schema.FEISHU_OTP_KEY,
        )


def _dl28_resolve_otp_key(key_path=None, provided=None, key_provenance=None, *, read_only=False):
    """Resolve the effective OTP key purely unless recovering a pending commit journal."""
    existing_key = None
    if key_path is not None:
        target = Path(key_path)
        if read_only:
            _dl28_check_pending_commit_read_only(target.parent)
        else:
            pending_path = target.parent / _DL28_PENDING_COMMIT_NAME
            if pending_path.exists() or pending_path.is_symlink():
                try:
                    with _dl28_publication_lock(target.parent, create_otp=False) as inst_held:
                        _dl28_resolve_outstanding_publication(target.parent, install_lock_held=inst_held)
                        _dl28_recover_pending_commit(target.parent)
                except ConfigError:
                    raise
                except OSError as exc:
                    raise ConfigError(
                        "OTP_COMMIT_RECOVERY_FAILED",
                        "Pending OTP commit journal could not be recovered.",
                        schema.FEISHU_OTP_KEY,
                    ) from exc
        if target.exists() or target.is_symlink():
            existing_key = _dl28_read_existing_otp_key(target)
    return _dl28_select_otp_key(
        existing_key=existing_key,
        provided=provided,
        key_provenance=key_provenance,
    )


def dl28_megaui_env(state, key_path=None, explicit_otp_key=None, *, read_only=False):
    """MegaUI/Feishu environment for megaui-next; omits schema defaults and keeps rendering pure."""
    schema.dl28_validate_feishu_credentials(state)
    values = state["values"]
    provenance = state.get("provenance") or {}
    env = {}
    for key, name in _DL28_ENV_KEYS:
        if provenance.get(key) in (None, "default"):
            continue
        value = values.get(key)
        if value is None:
            continue
        env[name] = str(value).lower() if isinstance(value, bool) else str(value)
    if env.get("MEGA_SITE_NAME"):
        env["MEGA_WORKSPACE_NAME"] = env["MEGA_SITE_NAME"]
    if values.get("megaui.feishu.enabled"):
        env["AUTH_PROVIDER"] = "feishu"
        env["AUTH_MODE"] = "enterprise"
        env["FEISHU_APP_ID"] = str(values["megaui.feishu.app_id"])
        env["FEISHU_APP_SECRET"] = str(values["megaui.feishu.app_secret"])
        if explicit_otp_key not in (None, ""):
            if read_only and key_path is not None:
                _dl28_check_pending_commit_read_only(Path(key_path).parent)
            env["ENTERPRISE_OTP_HMAC_KEY"] = schema._dl28_assert_otp_key(explicit_otp_key)
        else:
            env["ENTERPRISE_OTP_HMAC_KEY"] = _dl28_resolve_otp_key(
                key_path=key_path,
                provided=values.get("megaui.feishu.otp_hmac_key"),
                key_provenance=provenance.get(schema.FEISHU_OTP_KEY),
                read_only=read_only,
            )
    else:
        if str(env.get("AUTH_MODE") or "").strip().lower() != "legacy":
            env.pop("AUTH_MODE", None)
        if provenance.get(schema.FEISHU_ENABLED) not in (None, "default"):
            env["AUTH_PROVIDER"] = ""
            if provenance.get(schema.AUTH_MODE) in (None, "default") or "AUTH_MODE" not in env:
                env["AUTH_MODE"] = "legacy"
    return env


def dl28_public_env(env):
    """Diagnostics-safe copy: every Feishu/MegaUI secret becomes ``<redacted>``."""
    secret_keys = _dl28_web_secret_env_keys()
    return {name: ("<redacted>" if name in secret_keys else value) for name, value in env.items()}


def _dl28_build_model_with_otp(state, config=None, include_gateway=None, explicit_otp_key=None, *, read_only=False):
    schema.dl28_validate_feishu_credentials(state)
    model = _DL28_BASE_BUILD_MODEL(state, config=config, include_gateway=include_gateway)
    services = model.get("services") or {}
    if "megaui-next" not in services:
        return model
    values = state["values"]
    authority = os.path.join(values["deployment.deploy_dir"], "secrets", values["deployment.project_name"])
    key_path = dl28_otp_key_path(authority) if values.get("megaui.feishu.enabled") else None
    env = dl28_megaui_env(state, key_path=key_path, explicit_otp_key=explicit_otp_key, read_only=read_only)
    if env:
        services["megaui-next"].setdefault("environment", {}).update(env)
    return model


def build_model(state, config=None, include_gateway=None, *, read_only=False):
    """Pure Base + DL-08/DL-44 model plus the DL-28 MegaUI environment for megaui-next."""
    return _dl28_build_model_with_otp(state, config=config, include_gateway=include_gateway, read_only=read_only)


def _dl28_render_with_otp(state, explicit_otp_key=None, *, config=None, images_only=False):
    if images_only:
        model = build_image_only_model(state)
        model = _wave1d_overlay_feature_model(model, state, explicit_otp_key=explicit_otp_key)
    else:
        model = _dl28_build_model_with_otp(state, config=config, explicit_otp_key=explicit_otp_key)
    apply_images(model, state, config=config)
    return emit_model(model)


def _dl28_otp_meta_payload(key_path, *, post_exists, post_sha256, key_changed, post_writer_id=None):
    return json.dumps(
        {
            "key_changed": bool(key_changed),
            "key_path": str(key_path) if key_path is not None else "",
            "post_exists": bool(post_exists),
            "post_sha256": post_sha256 or "",
            "post_writer_id": str(post_writer_id) if post_writer_id else "",
        },
        sort_keys=True,
    ).encode("utf-8")


def _dl28_write_otp_meta(otp_meta_out, key_path, *, key_changed=False, payload=None):
    if not otp_meta_out:
        return
    meta_path = assert_writable_output(otp_meta_out)
    _dl28_assert_safe_path(meta_path)
    meta_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if payload is None:
        exists = (key_path is not None) and (key_path.exists() and not key_path.is_symlink())
        sha_hex = _dl28_file_sha256(key_path) if exists else ""
        payload = _dl28_otp_meta_payload(
            key_path,
            post_exists=bool(exists),
            post_sha256=sha_hex or "",
            key_changed=key_changed,
        )
    _dl28_write_bytes_atomic(meta_path, payload, 0o600)


def _dl28_check_path_collisions(dest_path, meta_path, key_path):
    """Reject path aliasing among override, metadata, OTP key, lock, journal, and backup files."""
    protected = {}
    protected_dirs = {}
    if key_path is not None:
        priv_dir = key_path.parent
        auth_root = priv_dir.parent
        sm = _dl28_secrets_mgr()
        gen_name = sm.GENERATION_FILE if sm is not None else ".generation.json"
        pub_tx_name = sm.PUBLISH_TX if sm is not None else ".install-publish.pending.json"
        pub_snap_name = sm.PUBLISH_COMPOSE_SNAP if sm is not None else ".install-publish.compose.snapshot"
        pub_snap_dir_name = sm.PUBLISH_SNAP_DIR if sm is not None else ".install-publish.snaps"
        first_tx_name = sm.FIRST_PUBLISH_TX if sm is not None else ".external-publish.pending.json"
        web_init_name = sm.WEBSITE_INIT_PENDING if sm is not None else ".website-db-init.pending.json"
        ext_stage_name = sm.EXTERNAL_STAGE_DIR if sm is not None else ".external-stage.pending"
        pub_stage_name = sm.PUBLISH_LIVE_STAGE_DIR if sm is not None else ".publish-stage.pending"
        restore_stage_name = sm.RESTORE_STAGE_DIR if sm is not None else ".restore-live.stage"
        wal_name = sm.WAL if sm is not None else "secrets-rotation.pending.json"
        managed_env_names = (
            sorted(set(sm.MANAGED_ENV_FILENAMES) | {f"{name}.env" for name in sm.RETIRED_MEGAUI_ALIASES})
            if sm is not None
            else (
                "mega2-migrator.env",
                "mega2.env",
                "megaui-collab.env",
                "megaui-next.env",
                "postgres.env",
                "rustfs-init.env",
                "rustfs.env",
                "website-db-init.env",
                "website-next.env",
            )
        )
        protected = {
            key_path: "OTP HMAC key file",
            priv_dir / ".otp-key.lock": "OTP lock file",
            priv_dir / _DL28_OTP_OWNER_NAME: "OTP key owner metadata",
            priv_dir / _DL28_PENDING_COMMIT_NAME: "OTP commit journal",
            priv_dir / _DL28_PRIOR_OVERRIDE_BAK_NAME: "OTP prior override backup",
            auth_root / "install.lock": "project install lock file",
            auth_root / gen_name: "publication generation metadata",
            auth_root / pub_tx_name: "publication transaction journal",
            auth_root / pub_snap_name: "publication compose snapshot",
            auth_root / pub_snap_dir_name: "publication snapshot directory",
            auth_root / first_tx_name: "external first-publish journal",
            auth_root / web_init_name: "website DB init journal",
            auth_root / ext_stage_name: "external staging directory",
            auth_root / pub_stage_name: "publication live staging directory",
            auth_root / restore_stage_name: "publication restore staging directory",
            auth_root / wal_name: "secrets rotation journal",
            auth_root / "deploy-local.compose.yml": "live Compose file",
            priv_dir: "OTP private directory",
        }
        for env_name in managed_env_names:
            protected[auth_root / env_name] = f"managed service env file ({env_name})"
        protected_dirs = {
            priv_dir: "OTP private directory",
            auth_root / pub_snap_dir_name: "publication snapshot directory",
            auth_root / ext_stage_name: "external staging directory",
            auth_root / pub_stage_name: "publication live staging directory",
            auth_root / restore_stage_name: "publication restore staging directory",
        }

    def _check_target(target, label):
        if target in protected:
            raise ConfigError(
                "UNSAFE_CREDENTIAL_FILE",
                f"{label} collides with {protected[target]}.",
                schema.FEISHU_OTP_KEY,
            )
        for pdir, desc in protected_dirs.items():
            if pdir in target.parents:
                raise ConfigError(
                    "UNSAFE_CREDENTIAL_FILE",
                    f"{label} collides with {desc}.",
                    schema.FEISHU_OTP_KEY,
                )

    if dest_path is not None:
        _check_target(dest_path, "Output destination")
    if meta_path is not None:
        if dest_path is not None and meta_path == dest_path:
            raise ConfigError(
                "UNSAFE_CREDENTIAL_FILE",
                "OTP metadata path collides with output destination.",
                schema.FEISHU_OTP_KEY,
            )
        _check_target(meta_path, "OTP metadata path")


def _dl28_write_disabled_outputs(
    state,
    resolved_dest,
    resolved_meta,
    meta_key_path,
    *,
    config=None,
    images_only=False,
):
    """Write disabled-Feishu override and metadata, restoring prior dest if metadata fails."""
    text = render_state(state, config=config, images_only=images_only)
    prior_dest = None
    prior_dest_exists = False
    prior_dest_mode = 0o600
    prior_dest_sha256 = None
    if resolved_dest and (resolved_dest.exists() or resolved_dest.is_symlink()):
        dest_info, dest_handle = _dl28_open_regular(
            resolved_dest, max_bytes=_DL28_MAX_PRIOR_OVERRIDE_BYTES, binary=True
        )
        with dest_handle:
            prior_dest = dest_handle.read()
        prior_dest_exists = True
        prior_dest_mode = stat.S_IMODE(dest_info.st_mode)
        prior_dest_sha256 = hashlib.sha256(prior_dest).hexdigest()
    dest_written = False
    try:
        if resolved_dest:
            write_generated(resolved_dest, text, mode=0o600)
            dest_written = True
        if resolved_meta is not None:
            _dl28_write_otp_meta(resolved_meta, meta_key_path, key_changed=False)
    except BaseException:
        if resolved_dest and resolved_dest.parent.exists():
            need_restore = dest_written
            if not need_restore:
                cur_exists = resolved_dest.exists() or resolved_dest.is_symlink()
                if cur_exists != prior_dest_exists:
                    need_restore = True
                elif cur_exists and prior_dest_exists:
                    try:
                        need_restore = (
                            resolved_dest.read_bytes() != prior_dest
                            or stat.S_IMODE(resolved_dest.lstat().st_mode) != prior_dest_mode
                        )
                    except OSError:
                        need_restore = True
            if need_restore:
                _dl28_restore_target(resolved_dest, prior_dest_exists, prior_dest, prior_dest_mode)
                _dl28_verify_restored(
                    resolved_dest,
                    prior_dest_exists,
                    prior_dest_sha256,
                    expected_mode=prior_dest_mode,
                )
        raise


def _dl28_commit_rendered(
    state,
    dest,
    *,
    config=None,
    images_only=False,
    dest_ephemeral=False,
    otp_meta_out=None,
    expect_pre_sha=None,
):
    """Validate credentials & existing OTP key under lock, stage both outputs, and commit atomically."""
    resolved_dest = assert_writable_output(dest) if dest else None
    resolved_meta = None
    if otp_meta_out:
        resolved_meta = assert_writable_output(otp_meta_out)
        _dl28_assert_safe_path(resolved_meta)
    schema.dl28_validate_feishu_credentials(state)
    values = state["values"]
    deploy_dir = values.get("deployment.deploy_dir")
    project_name = values.get("deployment.project_name")
    key_path = None
    if deploy_dir and project_name:
        authority = os.path.join(str(deploy_dir), "secrets", str(project_name))
        key_path = schema._assert_no_symlink_path(dl28_otp_key_path(authority)).resolve()
        _dl28_assert_safe_path(key_path)
    _dl28_check_path_collisions(resolved_dest, resolved_meta, key_path)
    needs_otp = bool(resolved_dest and values.get("deployment.mode") == "megaui" and values.get("megaui.feishu.enabled"))
    expected_pre = None if expect_pre_sha is None else ("" if expect_pre_sha in ("", "-") else str(expect_pre_sha))
    if not needs_otp:
        has_output_target = (resolved_dest is not None) or (resolved_meta is not None)
        if key_path is not None:
            if has_output_target:
                with _dl28_publication_lock(key_path.parent, create_otp=True) as inst_held:
                    _dl28_resolve_outstanding_publication(key_path.parent, install_lock_held=inst_held)
                    _dl28_recover_pending_commit(key_path.parent)
                    if expected_pre is not None:
                        pre_live_sha = _dl28_file_sha256(key_path) or ""
                        if pre_live_sha != expected_pre:
                            raise ConfigError(
                                "OTP_GENERATION_MISMATCH",
                                "OTP key changed concurrently before commit.",
                                schema.FEISHU_OTP_KEY,
                            )
                    _dl28_write_disabled_outputs(
                        state,
                        resolved_dest,
                        resolved_meta,
                        key_path,
                        config=config,
                        images_only=images_only,
                    )
            else:
                priv_dir = key_path.parent
                pending_path = priv_dir / _DL28_PENDING_COMMIT_NAME
                sm_mod = _dl28_secrets_mgr()
                has_pub_tx = bool(sm_mod is not None and os.path.lexists(priv_dir.parent / sm_mod.PUBLISH_TX))
                if (priv_dir.exists() or priv_dir.is_symlink()) and (
                    has_pub_tx or pending_path.exists() or pending_path.is_symlink() or expected_pre is not None
                ):
                    with _dl28_publication_lock(priv_dir, create_otp=False) as inst_held:
                        _dl28_resolve_outstanding_publication(priv_dir, install_lock_held=inst_held)
                        _dl28_recover_pending_commit(priv_dir)
                        if expected_pre is not None:
                            pre_live_sha = _dl28_file_sha256(key_path) or ""
                            if pre_live_sha != expected_pre:
                                raise ConfigError(
                                    "OTP_GENERATION_MISMATCH",
                                    "OTP key changed concurrently before commit.",
                                    schema.FEISHU_OTP_KEY,
                                )
                elif has_pub_tx:
                    _dl28_resolve_outstanding_publication_only(priv_dir.parent)
                if expected_pre is not None:
                    pre_live_sha = _dl28_file_sha256(key_path) or ""
                    if pre_live_sha != expected_pre:
                        raise ConfigError(
                            "OTP_GENERATION_MISMATCH",
                            "OTP key changed concurrently before commit.",
                            schema.FEISHU_OTP_KEY,
                        )
                _dl28_write_disabled_outputs(
                    state,
                    None,
                    None,
                    None,
                    config=config,
                    images_only=images_only,
                )
        else:
            _dl28_write_disabled_outputs(
                state,
                resolved_dest,
                resolved_meta,
                None,
                config=config,
                images_only=images_only,
            )
        return 0, {"message": "", "suggestions": [], "keys": []}
    provided = values.get("megaui.feishu.otp_hmac_key")
    if provided not in (None, ""):
        provided = schema._dl28_assert_otp_key(provided)
    dest_path = resolved_dest
    if not dest_path.parent.exists():
        dest_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _dl28_publication_lock(key_path.parent, create_otp=True) as inst_held:
        _dl28_resolve_outstanding_publication(key_path.parent, install_lock_held=inst_held)
        _dl28_recover_pending_commit(key_path.parent)
        existing_key = None
        if key_path.exists() or key_path.is_symlink():
            existing_key = _dl28_read_existing_otp_key(key_path)
        pre_live_sha = _dl28_file_sha256(key_path) or ""
        if expected_pre is not None and pre_live_sha != expected_pre:
            raise ConfigError(
                "OTP_GENERATION_MISMATCH",
                "OTP key changed concurrently before commit.",
                schema.FEISHU_OTP_KEY,
            )
        key_prov = (state.get("provenance") or {}).get(schema.FEISHU_OTP_KEY)
        effective_key = _dl28_select_otp_key(
            existing_key=existing_key,
            provided=provided,
            key_provenance=key_prov,
        )
        text = _dl28_render_with_otp(state, explicit_otp_key=effective_key, config=config, images_only=images_only)
        prior_dest = None
        prior_dest_mode = 0o600
        if dest_path.exists() or dest_path.is_symlink():
            dest_info, dest_handle = _dl28_open_regular(dest_path, max_bytes=_DL28_MAX_PRIOR_OVERRIDE_BYTES, binary=True)
            with dest_handle:
                prior_dest = dest_handle.read()
            prior_dest_mode = stat.S_IMODE(dest_info.st_mode)
        prior_key = None
        if key_path.exists() or key_path.is_symlink():
            _, key_handle = _dl28_open_regular(key_path, binary=True)
            with key_handle:
                prior_key = key_handle.read()
        need_key_write = (existing_key is None) or (effective_key != existing_key)
        key_changed = bool(need_key_write)
        prior_owner = _dl28_read_otp_owner(key_path.parent) if need_key_write else None
        compose_writer_id = f"compose-{os.urandom(16).hex()}" if need_key_write else None
        tmp_dest_fd, tmp_dest_name = tempfile.mkstemp(prefix=dest_path.name + ".tmp-", dir=dest_path.parent)
        tmp_key_name = None
        pending_path = key_path.parent / _DL28_PENDING_COMMIT_NAME
        prior_dest_bak_path = key_path.parent / _DL28_PRIOR_OVERRIDE_BAK_NAME
        pending_written = False
        prior_dest_bak_written = False
        expected_new_key_sha256 = hashlib.sha256((effective_key + "\n").encode("utf-8")).hexdigest()
        post_key_sha256 = expected_new_key_sha256 if need_key_write else pre_live_sha
        meta_payload = None
        expected_meta_sha256 = None
        if resolved_meta is not None:
            meta_payload = _dl28_otp_meta_payload(
                key_path,
                post_exists=True,
                post_sha256=post_key_sha256,
                key_changed=key_changed,
                post_writer_id=compose_writer_id,
            )
            expected_meta_sha256 = hashlib.sha256(meta_payload).hexdigest()
        expected_new_override_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        prior_key_sha256 = hashlib.sha256(prior_key).hexdigest() if prior_key is not None else None
        prior_dest_sha256 = hashlib.sha256(prior_dest).hexdigest() if prior_dest is not None else None
        prior_dest_size = len(prior_dest) if prior_dest is not None else 0
        try:
            os.fchmod(tmp_dest_fd, 0o600)
            with os.fdopen(tmp_dest_fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            if need_key_write:
                tmp_key_fd, tmp_key_name = tempfile.mkstemp(prefix=key_path.name + ".tmp-", dir=key_path.parent)
                os.fchmod(tmp_key_fd, 0o600)
                with os.fdopen(tmp_key_fd, "w", encoding="utf-8") as handle:
                    handle.write(effective_key + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                _dl28_fsync_dir(dest_path.parent)
                if key_path.parent != dest_path.parent:
                    _dl28_fsync_dir(key_path.parent)
                bak_name = _DL28_PRIOR_OVERRIDE_BAK_NAME if prior_dest is not None else None
                pending_payload = _dl28_pending_payload(
                    phase="committing",
                    key_path=key_path,
                    dest_path=dest_path,
                    tmp_key_name=tmp_key_name,
                    tmp_dest_name=tmp_dest_name,
                    expected_new_key_sha256=expected_new_key_sha256,
                    expected_new_override_sha256=expected_new_override_sha256,
                    prior_key=prior_key,
                    prior_dest_exists=prior_dest is not None,
                    prior_dest_sha256=prior_dest_sha256,
                    prior_dest_size=prior_dest_size,
                    prior_dest_mode=prior_dest_mode,
                    prior_dest_backup_name=bak_name,
                    dest_ephemeral=dest_ephemeral,
                    meta_path=str(resolved_meta) if resolved_meta is not None else None,
                    expected_meta_sha256=expected_meta_sha256,
                    writer_id=compose_writer_id,
                    prior_owner=prior_owner,
                )
                rb_payload = _dl28_pending_payload(
                    phase="rolling_back",
                    key_path=key_path,
                    dest_path=dest_path,
                    tmp_key_name=tmp_key_name,
                    tmp_dest_name=tmp_dest_name,
                    expected_new_key_sha256=expected_new_key_sha256,
                    expected_new_override_sha256=expected_new_override_sha256,
                    prior_key=prior_key,
                    prior_dest_exists=prior_dest is not None,
                    prior_dest_sha256=prior_dest_sha256,
                    prior_dest_size=prior_dest_size,
                    prior_dest_mode=prior_dest_mode,
                    prior_dest_backup_name=bak_name,
                    dest_ephemeral=dest_ephemeral,
                    meta_path=str(resolved_meta) if resolved_meta is not None else None,
                    expected_meta_sha256=expected_meta_sha256,
                    writer_id=compose_writer_id,
                    prior_owner=prior_owner,
                )
                if len(pending_payload) > _DL28_MAX_JOURNAL_BYTES or len(rb_payload) > _DL28_MAX_JOURNAL_BYTES:
                    raise ConfigError(
                        "UNSAFE_CREDENTIAL_FILE",
                        "OTP commit journal exceeds maximum allowed size.",
                        schema.FEISHU_OTP_KEY,
                    )
                if prior_dest is not None:
                    _dl28_write_bytes_atomic(prior_dest_bak_path, prior_dest, 0o600, prefix=".prior-")
                    prior_dest_bak_written = True
                _dl28_write_bytes_atomic(pending_path, pending_payload, 0o600)
                pending_written = True
            elif stat.S_IMODE(key_path.lstat().st_mode) != 0o600:
                os.chmod(key_path, 0o600)
            key_replaced = False
            dest_replaced = False
            committed = False
            try:
                if tmp_key_name is not None:
                    _dl28_write_otp_owner(
                        key_path.parent,
                        writer_id=compose_writer_id,
                        key_sha256=expected_new_key_sha256,
                    )
                    os.replace(tmp_key_name, key_path)
                    key_replaced = True
                    tmp_key_name = None
                os.replace(tmp_dest_name, dest_path)
                dest_replaced = True
                tmp_dest_name = None
                _dl28_fsync_dir(key_path.parent)
                if dest_path.parent != key_path.parent:
                    _dl28_fsync_dir(dest_path.parent)
                if resolved_meta is not None:
                    actual_key_changed = bool(key_replaced)
                    meta_for_write = (
                        meta_payload
                        if actual_key_changed == key_changed
                        else _dl28_otp_meta_payload(
                            key_path,
                            post_exists=True,
                            post_sha256=post_key_sha256 if actual_key_changed else pre_live_sha,
                            key_changed=actual_key_changed,
                            post_writer_id=compose_writer_id if actual_key_changed else None,
                        )
                    )
                    _dl28_write_otp_meta(resolved_meta, key_path, key_changed=actual_key_changed, payload=meta_for_write)
                if pending_written:
                    pending_path.unlink(missing_ok=True)
                    _dl28_fsync_dir(key_path.parent)
                    pending_written = False
                committed = True
            except BaseException:
                if committed:
                    raise
                if pending_written:
                    _dl28_write_bytes_atomic(pending_path, rb_payload, 0o600)
                key_changed_on_disk = key_replaced
                if not key_changed_on_disk and tmp_key_name is not None:
                    cur_key_exists = key_path.exists() or key_path.is_symlink()
                    if cur_key_exists != (prior_key is not None):
                        key_changed_on_disk = True
                    elif cur_key_exists and prior_key is not None:
                        key_changed_on_disk = _dl28_file_sha256(key_path) != prior_key_sha256
                dest_changed_on_disk = dest_replaced
                if not dest_changed_on_disk and dest_path.parent.exists():
                    cur_dest_exists = dest_path.exists() or dest_path.is_symlink()
                    if cur_dest_exists != (prior_dest is not None):
                        dest_changed_on_disk = True
                    elif cur_dest_exists and prior_dest is not None:
                        cur_dest_sha = _dl28_file_sha256(dest_path)
                        if cur_dest_sha != prior_dest_sha256 or stat.S_IMODE(dest_path.lstat().st_mode) != prior_dest_mode:
                            dest_changed_on_disk = True
                if key_changed_on_disk:
                    _dl28_restore_target(key_path, prior_key is not None, prior_key, 0o600)
                if compose_writer_id is not None and (key_changed_on_disk or pending_written):
                    _dl28_restore_otp_owner(
                        key_path.parent,
                        prior_owner,
                        expected_writer_id=compose_writer_id,
                    )
                if dest_changed_on_disk:
                    _dl28_restore_target(dest_path, prior_dest is not None, prior_dest, prior_dest_mode)
                    _dl28_verify_restored(dest_path, prior_dest is not None, prior_dest_sha256, expected_mode=prior_dest_mode)
                if pending_written:
                    _dl28_verify_restored(key_path, prior_key is not None, prior_key_sha256)
                    _dl28_verify_restored(dest_path, prior_dest is not None, prior_dest_sha256, expected_mode=prior_dest_mode)
                    pending_path.unlink(missing_ok=True)
                    _dl28_fsync_dir(key_path.parent)
                    pending_written = False
                if prior_dest_bak_written:
                    prior_dest_bak_path.unlink(missing_ok=True)
                    _dl28_fsync_dir(key_path.parent)
                    prior_dest_bak_written = False
                raise
            # Post-commit backup cleanup runs outside rollback so committed key and override stay paired.
            if committed and prior_dest_bak_written:
                try:
                    prior_dest_bak_path.unlink(missing_ok=True)
                    _dl28_fsync_dir(key_path.parent)
                except OSError:
                    pass
                finally:
                    prior_dest_bak_written = False
        finally:
            pending_absent = False
            try:
                pending_absent = not (pending_path.exists() or pending_path.is_symlink())
            except OSError:
                pending_absent = False
            if prior_dest_bak_written and not pending_written and pending_absent:
                try:
                    prior_dest_bak_path.unlink(missing_ok=True)
                except OSError:
                    pass
            for leftover in (tmp_dest_name, tmp_key_name):
                if leftover:
                    try:
                        os.unlink(leftover)
                    except FileNotFoundError:
                        pass
    return 0, {"message": "", "suggestions": [], "keys": []}


def _dl28_strip_web_secrets_text(text):
    """Strip inline web-secret env entries from an override YAML/JSON text before persisting."""
    secret_keys = _dl28_web_secret_env_keys()
    if text.lstrip().startswith("{"):
        try:
            doc = json.loads(text)
        except ValueError as exc:
            raise ConfigError("INVALID_VALUE", "Invalid JSON in override while stripping web secrets.") from exc
        if not isinstance(doc, dict):
            raise ConfigError("INVALID_VALUE", "Override JSON must be an object.")
        services = doc.get("services")
        if isinstance(services, dict):
            for spec in services.values():
                if not isinstance(spec, dict):
                    continue
                env = spec.get("environment")
                if isinstance(env, dict):
                    for k in list(env):
                        if k in secret_keys:
                            env.pop(k, None)
                    if not env:
                        spec.pop("environment", None)
                elif isinstance(env, list):
                    filtered = [
                        item for item in env
                        if not (isinstance(item, str) and "=" in item and item.split("=", 1)[0].strip().strip("\"'") in secret_keys)
                    ]
                    if filtered:
                        spec["environment"] = filtered
                    else:
                        spec.pop("environment", None)
        return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"

    out = []
    env_indent = None
    env_header = None
    env_children = []

    def flush_env():
        nonlocal env_indent, env_header, env_children
        if env_header is not None and any(
            child.strip() and not child.lstrip(" ").startswith("#") for child in env_children
        ):
            out.append(env_header)
            out.extend(env_children)
        env_indent = None
        env_header = None
        env_children = []

    for line in text.splitlines(keepends=True):
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if env_indent is not None:
            if not stripped.strip() or stripped.startswith("#"):
                env_children.append(line)
                continue
            if indent > env_indent:
                key = None
                if stripped.startswith("- "):
                    item = stripped[2:].strip()
                    if "=" in item:
                        key = item.split("=", 1)[0].strip().strip("\"'")
                elif ":" in stripped:
                    key = stripped.split(":", 1)[0].strip().strip("\"'")
                if key in secret_keys:
                    continue
                env_children.append(line)
                continue
            flush_env()
        if stripped.strip() == "environment:":
            env_indent = indent
            env_header = line
            env_children = []
            continue
        out.append(line)
    flush_env()
    return "".join(out)


def _dl28_otp_restore_locked(
    private_dir,
    pre_state,
    pre_sha,
    pre_sz_s,
    bak_file_arg,
    post_armed_s,
    post_exists_s,
    post_sha,
    post_writer_id="",
):
    """Verify generation, restore or delete ENTERPRISE_OTP_HMAC_KEY, fsync, and verify under one lock."""
    _dl28_assert_safe_path(private_dir)
    if pre_state not in ("present", "absent"):
        raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Invalid pre-snapshot state for OTP restore.", schema.FEISHU_OTP_KEY)
    pre_sz = int(pre_sz_s)
    bak_bytes = None
    if pre_state == "present":
        if not bak_file_arg or bak_file_arg == "-":
            raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Missing OTP key backup file.", schema.FEISHU_OTP_KEY)
        bak_path = Path(bak_file_arg)
        _dl28_assert_safe_path(bak_path)
        _, bak_handle = _dl28_open_regular(bak_path, binary=True)
        with bak_handle:
            bak_bytes = bak_handle.read()
        if hashlib.sha256(bak_bytes).hexdigest() != pre_sha or len(bak_bytes) != pre_sz:
            raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "OTP key backup verification failed.", schema.FEISHU_OTP_KEY)

    if not (private_dir.exists() or private_dir.is_symlink()):
        _dl28_resolve_outstanding_publication_only(private_dir.parent)
        if not (private_dir.exists() or private_dir.is_symlink()):
            if pre_state == "absent":
                if post_armed_s == "1" and post_exists_s == "1":
                    raise ConfigError("OTP_GENERATION_MISMATCH", "Expected OTP key is missing; refusing stale rollback.", schema.FEISHU_OTP_KEY)
                return 0
            raise ConfigError("OTP_GENERATION_MISMATCH", "OTP private directory is missing.", schema.FEISHU_OTP_KEY)

    with _dl28_publication_lock(private_dir, create_otp=False) as inst_held:
        _dl28_resolve_outstanding_publication(private_dir, install_lock_held=inst_held)
        _dl28_recover_pending_commit(private_dir)
        key_file = private_dir / "ENTERPRISE_OTP_HMAC_KEY"
        live_exists = key_file.exists() or key_file.is_symlink()
        live_sha = None
        live_sz = 0
        live_mode = None
        if live_exists:
            info, handle = _dl28_open_regular(key_file, binary=True)
            with handle:
                raw = handle.read()
            live_sha = hashlib.sha256(raw).hexdigest()
            live_sz = len(raw)
            live_mode = stat.S_IMODE(info.st_mode)

        if pre_state == "absent":
            if not live_exists:
                _dl28_fsync_dir(private_dir)
                return 0
        elif live_exists and live_sha == pre_sha and live_sz == pre_sz and live_mode == 0o600:
            _dl28_fsync_dir(private_dir)
            return 0

        if post_armed_s != "1":
            raise ConfigError(
                "OTP_GENERATION_MISMATCH",
                "OTP key changed without evidence of this run's write; refusing rollback.",
                schema.FEISHU_OTP_KEY,
            )
        exp_post_exists = post_exists_s == "1"
        if live_exists != exp_post_exists or (exp_post_exists and live_sha != post_sha):
            raise ConfigError(
                "OTP_GENERATION_MISMATCH",
                "OTP key changed concurrently; refusing to overwrite newer generation.",
                schema.FEISHU_OTP_KEY,
            )
        if exp_post_exists:
            cur_owner = _dl28_read_otp_owner(private_dir)
            if (
                not post_writer_id
                or not isinstance(cur_owner, dict)
                or cur_owner.get("writer_id") != post_writer_id
                or cur_owner.get("key_sha256") != post_sha
            ):
                raise ConfigError(
                    "OTP_GENERATION_MISMATCH",
                    "OTP key is owned by another writer; refusing stale rollback.",
                    schema.FEISHU_OTP_KEY,
                )

        if pre_state == "present":
            _dl28_restore_bytes_atomic(key_file, bak_bytes, 0o600)
            info, handle = _dl28_open_regular(key_file, binary=True)
            with handle:
                restored_raw = handle.read()
            if stat.S_IMODE(info.st_mode) != 0o600:
                raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Restored OTP key has unexpected mode.", schema.FEISHU_OTP_KEY)
            if hashlib.sha256(restored_raw).hexdigest() != pre_sha or len(restored_raw) != pre_sz:
                raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Restored OTP key digest mismatch.", schema.FEISHU_OTP_KEY)
            _dl28_write_otp_owner(
                private_dir,
                writer_id=f"restore-{os.urandom(16).hex()}",
                key_sha256=pre_sha,
            )
        else:
            try:
                key_file.unlink()
            except FileNotFoundError:
                pass
            _dl28_fsync_dir(private_dir)
            if key_file.exists() or key_file.is_symlink():
                raise ConfigError("OTP_COMMIT_RECOVERY_FAILED", "Failed to remove uncommitted OTP key.", schema.FEISHU_OTP_KEY)
            (private_dir / _DL28_OTP_OWNER_NAME).unlink(missing_ok=True)
        _dl28_fsync_dir(private_dir)
    return 0


_DL28_BASE_CLI = _cli


def _dl28_cli(argv):
    command = argv[0] if argv else ""
    if command == "dl28-recover-pending" and len(argv) == 2:
        private_dir = Path(argv[1])
        safe_priv = _dl28_assert_safe_path(private_dir)
        auth_root = safe_priv.parent
        sm = _dl28_secrets_mgr()
        has_pub_tx = bool(
            sm is not None
            and (auth_root.exists() or auth_root.is_symlink())
            and os.path.lexists(auth_root / sm.PUBLISH_TX)
        )
        if safe_priv.exists() or safe_priv.is_symlink():
            pending_path = safe_priv / _DL28_PENDING_COMMIT_NAME
            if has_pub_tx or pending_path.exists() or pending_path.is_symlink():
                with _dl28_publication_lock(safe_priv, create_otp=False) as inst_held:
                    _dl28_resolve_outstanding_publication(safe_priv, install_lock_held=inst_held)
                    _dl28_recover_pending_commit(safe_priv)
        elif has_pub_tx:
            _dl28_resolve_outstanding_publication_only(auth_root)
        return 0
    if command == "dl28-otp-snapshot" and len(argv) == 3:
        private_dir = Path(argv[1])
        bak_file = Path(argv[2])
        _dl28_assert_safe_path(private_dir)
        _dl28_assert_safe_path(bak_file)
        if not (private_dir.exists() or private_dir.is_symlink()):
            _dl28_resolve_outstanding_publication_only(private_dir.parent)
            if not (private_dir.exists() or private_dir.is_symlink()):
                sys.stdout.write("absent - 0\n")
                return 0
        with _dl28_publication_lock(private_dir, create_otp=False) as inst_held:
            _dl28_resolve_outstanding_publication(private_dir, install_lock_held=inst_held)
            _dl28_recover_pending_commit(private_dir)
            key_file = private_dir / "ENTERPRISE_OTP_HMAC_KEY"
            if key_file.exists() or key_file.is_symlink():
                _, handle = _dl28_open_regular(key_file, binary=True)
                with handle:
                    raw = handle.read()
                sha_hex = hashlib.sha256(raw).hexdigest()
                _dl28_write_bytes_atomic(bak_file, raw, 0o600)
                sys.stdout.write(f"present {sha_hex} {len(raw)}\n")
            else:
                sys.stdout.write("absent - 0\n")
        return 0
    if command == "dl28-otp-restore" and len(argv) in (9, 10):
        private_dir = Path(argv[1])
        pre_state, pre_sha, pre_sz_s, bak_file_arg, post_armed_s, post_exists_s, post_sha = argv[2:9]
        post_writer_id = argv[9] if len(argv) == 10 else ""
        return _dl28_otp_restore_locked(
            private_dir,
            pre_state,
            pre_sha,
            pre_sz_s,
            bak_file_arg,
            post_armed_s,
            post_exists_s,
            post_sha,
            post_writer_id,
        )
    if command == "dl28-strip-web-secrets" and len(argv) == 3:
        src_path = schema._assert_no_symlink_path(argv[1], environ=os.environ)
        dst_path = assert_writable_output(argv[2])
        _, handle = _dl28_open_regular(src_path, max_bytes=_DL28_MAX_PRIOR_OVERRIDE_BYTES)
        try:
            with handle:
                raw_text = handle.read()
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError("INVALID_VALUE", "Could not read override file while stripping web secrets.") from exc
        stripped_text = _dl28_strip_web_secrets_text(raw_text)
        _dl28_write_bytes_atomic(dst_path, stripped_text.encode("utf-8"), 0o600)
        return 0
    return _DL28_BASE_CLI(argv)


_cli = _dl28_cli


def bind_label(readonly, shared, enforcing):
    """Return the DL-10 Compose bind suffix. Read-only mounts stay :ro."""
    from deploy_local.py import platform_probe as probe
    label = probe.suffix(bool(readonly), bool(shared), bool(enforcing))
    if readonly:
        if label != ":ro":
            raise ConfigError("INVALID_VALUE", "Read-only binds keep :ro.", key="volumes")
        return ":ro"
    if label not in ("", ":z", ":Z"):
        raise ConfigError("INVALID_VALUE", "Writable binds use :z or :Z.", key="volumes")
    return label


def render_bind_mount(source, target, *, readonly=False, shared=False, enforcing=False):
    """Render one bind using the mount suffix returned by the DL-10 probe."""
    return f"{source}:{target}{bind_label(readonly, shared, enforcing)}"


def render_bind_item(item):
    """Normalize a bind string or mapping into a Compose volume entry."""
    if isinstance(item, str):
        return item
    if not isinstance(item, dict):
        raise ConfigError("INVALID_VALUE", "Bind entries must be strings or mappings.", key="volumes")
    if item.get("type") == "volume":
        source = item.get("source") or item.get("target")
        target = item.get("target")
        if not source or not target:
            raise ConfigError("INVALID_VALUE", "Named volumes keep their source and target.", key="volumes")
        return f"{source}:{target}"
    source = item.get("source")
    target = item.get("target")
    if not source or not target:
        raise ConfigError("INVALID_VALUE", "Bind mounts need source and target.", key="volumes")
    if item.get("mount"):
        return item["mount"]
    selinux_mode = (item.get("bind") or {}).get("selinux") if isinstance(item.get("bind"), dict) else None
    if item.get("read_only"):
        return f"{source}:{target}:ro"
    if selinux_mode in ("z", "Z"):
        return f"{source}:{target}:{selinux_mode}"
    return render_bind_mount(
        source,
        target,
        readonly=bool(item.get("read_only", False)),
        shared=bool(item.get("shared", False)),
        enforcing=bool(item.get("enforcing", False)),
    )


def _merge_bind_string(raw, row):
    parts = raw.split(":")
    if len(parts) < 2:
        return row["mount"]
    suffix = row.get("suffix") or ""
    extra_opts = []
    if len(parts) >= 3 and parts[2]:
        extra_opts = [opt for opt in parts[2].split(",") if opt and opt not in ("ro", "z", "Z")]
    base = f"{parts[0]}:{parts[1]}"
    if suffix == ":ro":
        opts = ["ro", *extra_opts] if extra_opts else ["ro"]
        return f"{base}:{','.join(opts)}"
    selinux_flag = suffix.lstrip(":")
    opts = [*extra_opts]
    if selinux_flag:
        opts.append(selinux_flag)
    return f"{base}:{','.join(opts)}" if opts else base


def _bind_target(item):
    if isinstance(item, dict) and item.get("type") == "bind":
        return item.get("target")
    if isinstance(item, str) and item.startswith(("/", ".")) and ":" in item:
        parts = item.split(":")
        return parts[1] if len(parts) >= 2 else ""
    return None


def _bind_source(item):
    if isinstance(item, dict):
        return item.get("source")
    if isinstance(item, str) and ":" in item:
        return item.split(":", 1)[0]
    return None


def _row_source(row):
    mount = row.get("mount")
    target = row.get("target")
    suffix = row.get("suffix") or ""
    if not isinstance(mount, str) or not isinstance(target, str) or not target.startswith("/"):
        raise ConfigError("INVALID_VALUE", "Volume probe rows must include target and mount strings.", key=row.get("role"))
    tail = f":{target}{suffix}"
    if not mount.endswith(tail) or mount == tail:
        raise ConfigError("INVALID_VALUE", "Volume probe mount does not match its target.", key=row.get("role"))
    return mount[:-len(tail)]


def apply_volume_mounts(model, rows):
    """Merge probe labels onto the exact bind that was probed.

    A row matches one bind by role, target and source. Duplicate, missing or
    stale rows are refused. Nothing is appended, and the service image is left
    unchanged so a later pull policy can still resolve it.
    """
    if not isinstance(rows, list):
        raise ConfigError("INVALID_VALUE", "Volume probe evidence must be a list.", key="volumes")
    planned = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ConfigError("INVALID_VALUE", "Volume probe rows must be objects.", key="volumes")
        role = row.get("role")
        target = row.get("target")
        if not role or not target or not row.get("mount"):
            raise ConfigError("INVALID_VALUE", "Volume probe rows must include target and mount strings.", key=role or "volumes")
        key = (role, target)
        if key in seen:
            raise ConfigError("INVALID_VALUE", "Duplicate volume probe row.", key=role)
        seen.add(key)
        body = (model.get("services") or {}).get(role)
        if not isinstance(body, dict):
            raise ConfigError("INVALID_VALUE", "Unknown bind role.", key=role)
        matches = []
        for index, item in enumerate(body.get("volumes") or []):
            if _bind_target(item) == target:
                matches.append(index)
        if len(matches) != 1:
            raise ConfigError("INVALID_VALUE", "Volume probe row does not match a single bind.", key=role)
        item = body["volumes"][matches[0]]
        probed = os.path.realpath(_row_source(row))
        current = _bind_source(item)
        if not isinstance(current, str) or os.path.realpath(current) != probed:
            raise ConfigError("INVALID_VALUE", "Volume probe covered a different path.", key=role)
        planned.append((body, matches[0], row))
    for role, body in (model.get("services") or {}).items():
        if not isinstance(body, dict):
            continue
        for item in body.get("volumes") or []:
            target = _bind_target(item)
            if target and (role, target) not in seen:
                raise ConfigError("INVALID_VALUE", "Bind was not probed.", key=role)
    for body, index, row in planned:
        entry = body["volumes"][index]
        suffix = row.get("suffix") or ""
        if isinstance(entry, str):
            body["volumes"][index] = _merge_bind_string(entry, row)
            continue
        entry = copy.deepcopy(entry)
        if suffix == ":ro" or entry.get("read_only"):
            entry["read_only"] = True
            if isinstance(entry.get("bind"), dict):
                entry["bind"].pop("selinux", None)
                if not entry["bind"]:
                    entry.pop("bind", None)
        elif suffix in (":z", ":Z"):
            bind_opts = dict(entry.get("bind") or {})
            bind_opts["selinux"] = suffix[1:]
            entry["bind"] = bind_opts
        elif isinstance(entry.get("bind"), dict):
            entry["bind"].pop("selinux", None)
            if not entry["bind"]:
                entry.pop("bind", None)
        body["volumes"][index] = entry
    return model



# --- Wave 4/5 compose_gen constants & functions preserved cleanly ---
DL08_CEDAR_CONTAINER_PATH = "/run/mega2/cedar-policy.cedar"
OVERRIDE_WEBSITE_DB_INIT = "website-db-init"
PINNED_ACTIVE_NAMESPACE = "mega2-active"
PULL_POLICIES = ("always", "missing", "never")

def prepare(state, dest, records=None, probe=None, updates=None):
    """Probe active host binds. Conflicts return 2 and leave dest unwritten."""
    try:
        if dest:
            assert_writable_output(dest)
        applied = False
        for key, value in updates or []:
            coerced = schema.coerce_value(key, value, schema=schema.OPTIONS)
            schema.apply_value(state, key, coerced, "cli", schema=schema.OPTIONS)
            applied = True
        if applied:
            schema.derive_values(state, environ={})
        else:
            schema.dl28_validate_feishu_credentials(state)
        if probe is None:
            return prepare_dlwb_override(state, dest, probe_ports=True, updates=None)
        occupied = []
        for binding in schema.validate_port_bindings(state):
            if not binding.get("active"):
                continue
            if probe(binding["bind_ip"], binding.get("host_port", binding.get("port"))):
                occupied.append(binding)
        if occupied:
            names = " ".join(item["key"] for item in occupied)
            return 2, {
                "message": f"occupied host port for {names}",
                "suggestions": [],
                "keys": [item["key"] for item in occupied],
            }
        return _dl28_commit_rendered(state, dest)
    except ConfigError as exc:
        return 2, {"message": str(exc), "error": exc, "suggestions": [], "keys": [exc.key] if exc.key else []}


def _find_unresolved_host_nginx_configs(config):
    """Return structured safe metadata when host-network `nginx` leaves image-internal config unmounted and opaque."""
    if not isinstance(config, dict):
        return []
    nx_cfg = (config.get("services") or {}).get("nginx")
    if not isinstance(nx_cfg, dict) or (nx_cfg.get("network_mode") or "") != "host":
        return []
    mounts_by_dst = _collect_compose_nginx_mounts(nx_cfg)
    raw_cmd = nx_cfg.get("command")
    raw_ep = nx_cfg.get("entrypoint")
    if raw_cmd is None and raw_ep is None:
        root_conf, explicit_root, conf_prefix, g_directives = ("/etc/nginx/nginx.conf", False, "/etc/nginx", ())
    else:
        argv = _effective_mega2_argv(raw_cmd, raw_ep)
        root_conf, explicit_root, conf_prefix, g_directives = _parse_nginx_command(argv, strict=True)
    _, has_complete_config = _parse_nginx_mounted_bindings(
        mounts_by_dst,
        strict=True,
        root_conf=root_conf,
        explicit_root=explicit_root,
        conf_prefix=conf_prefix,
        g_directives=g_directives,
        raw_user=nx_cfg.get("user"),
    )
    if not has_complete_config or _nginx_has_unmounted_envsubst_templates(nx_cfg, mounts_by_dst):
        return [{"service": "nginx", "reason": "unmounted_image_config"}]
    return []


def dl08_cedar_volume(state):
    """Read-only bind mount of an explicitly configured host policy file."""
    values = state["values"]
    mode = values.get("cedar.enforcement") or "off"
    policy_path = values.get("cedar.policy_path")
    if mode == "off" or not policy_path:
        return None
    return f"{policy_path}:{DL08_CEDAR_CONTAINER_PATH}:ro"


def _dl28_install_otp_key_unlocked(target, explicit=None):
    _dl28_recover_pending_commit(target.parent)
    if target.exists() or target.is_symlink():
        existing = _dl28_read_existing_otp_key(target)
        if explicit is None:
            if stat.S_IMODE(target.lstat().st_mode) != 0o600:
                os.chmod(target, 0o600)
            return existing
        if explicit == existing:
            if stat.S_IMODE(target.lstat().st_mode) != 0o600:
                os.chmod(target, 0o600)
            return existing
        key = explicit
    else:
        key = explicit if explicit is not None else _dl28_generate_otp_key()
    fd, temporary = tempfile.mkstemp(prefix=target.name + ".tmp-", dir=target.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(key + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        _dl28_fsync_dir(target.parent)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    return key


def dl28_install_otp_key(path, provided=None):
    """Return the effective OTP key, preserving an existing valid key file by default.

    A manually supplied key must be a canonical unpadded base64url encoding of 32
    bytes; an absent key is generated from ``secrets.token_bytes(32)`` and written
    ``0600`` atomically under the private directory lock. Existing valid key files
    are reused without rewriting unless an explicit different key is supplied.
    """
    target = Path(path)
    explicit = None
    if provided not in (None, ""):
        explicit = schema._dl28_assert_otp_key(provided)
    _dl28_assert_safe_path(target)
    with _dl28_otp_lock(target.parent):
        return _dl28_install_otp_key_unlocked(target, explicit=explicit)


def pinned_reference(project, service):
    return f"{PINNED_ACTIVE_NAMESPACE}/{project}/{service}:current"


def effective_pull_policy(requested, *, pinned):
    policy = requested or "always"
    if policy not in PULL_POLICIES:
        raise ValueError(f"invalid pull policy: {policy}")
    if pinned:
        return "never"
    return policy


def pinned_override_model(project, services, *, bypass_website_db_init=False):
    model = {}
    for service in sorted(set(services)):
        entry = {"image": pinned_reference(project, service), "pull_policy": "never"}
        if bypass_website_db_init and service == OVERRIDE_WEBSITE_DB_INIT:
            entry["env_file"] = []
            entry["environment"] = {}
            entry["entrypoint"] = ["/bin/sh", "-c", "exit 0"]
            entry["command"] = []
        model[service] = entry
    return {"services": model}


def candidate_compose_model(digest_refs, platform=None):
    services = {}
    for service, ref in sorted(digest_refs.items()):
        entry = {"image": ref, "pull_policy": "missing"}
        if platform:
            entry["platform"] = platform
        services[service] = entry
    return {"services": services}


def _render_environment(mapping, indent):
    prefix = " " * indent
    lines = []
    for key in sorted(mapping):
        lines.append(f"{prefix}{key}: {json.dumps(mapping[key])}")
    return lines


def render_compose_model(model):
    """Deterministic YAML rendering for the service subset this installer writes."""
    lines = ["services:"]
    services = model.get("services") or {}
    for name in sorted(services):
        spec = services[name]
        lines.append(f"  {name}:")
        if "image" in spec:
            lines.append(f"    image: {spec['image']}")
        if "platform" in spec:
            lines.append(f"    platform: {spec['platform']}")
        if "pull_policy" in spec:
            lines.append(f"    pull_policy: {spec['pull_policy']}")
        if "env_file" in spec:
            value = spec["env_file"]
            if value == []:
                lines.append("    env_file: !override []")
            else:
                lines.append("    env_file: !override")
                for item in value:
                    lines.append(f"      - path: {item.get('path', '')}")
                    if "format" in item:
                        lines.append(f"        format: {item['format']}")
        if "environment" in spec:
            value = spec["environment"]
            if value == {}:
                lines.append("    environment: !override {}")
            else:
                lines.append("    environment: !override")
                lines.extend(_render_environment(value, 6))
        if "entrypoint" in spec:
            lines.append("    entrypoint: " + json.dumps(spec["entrypoint"]))
        if "command" in spec:
            lines.append("    command: " + json.dumps(spec["command"]))
    return "\n".join(lines) + "\n"


def render_pinned_override(project, services, *, bypass_website_db_init=False):
    return render_compose_model(
        pinned_override_model(project, services, bypass_website_db_init=bypass_website_db_init)
    )


def render_candidate_compose(digest_refs, platform=None):
    return render_compose_model(candidate_compose_model(digest_refs, platform=platform))


def apply_cli_pull_override(args, requested, *, pinned):
    """Return a new argv with the CLI --pull value downgraded to never when pinned."""
    policy = effective_pull_policy(requested, pinned=pinned)
    out = []
    skip_next = False
    replaced = False
    for index, item in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if item == "--pull":
            out.extend(["--pull", policy])
            if index + 1 < len(args):
                skip_next = True
            replaced = True
            continue
        if item.startswith("--pull="):
            out.append("--pull=" + policy)
            replaced = True
            continue
        out.append(item)
    if not replaced and policy != requested:
        out.extend(["--pull", policy])
    return out


def compose_up_args(project, files, services, *, op="deploy", pull="always", pinned=False):
    commands = {
        "deploy": ["up", "-d", "--wait"],
        "start": ["up", "-d"],
        "rebuild": ["up", "-d", "--force-recreate"],
    }
    if op not in commands:
        raise ValueError(f"unsupported compose operation: {op}")
    if not files:
        raise ValueError("compose files are required")
    policy = effective_pull_policy(pull, pinned=pinned)
    argv = ["compose", "-p", project]
    for path in files:
        argv.extend(["-f", str(path)])
    argv.extend(commands[op])
    argv.extend(["--pull", policy])
    argv.extend(str(service) for service in services)
    return argv


def disposable_compose(model, production, run_id, stand_ins):
    """Isolated stack for `test --mode=full-disposable`.

    Production external connections are replaced by the local stand-ins and the
    review-only web services are trimmed for the storage-only shape.
    """
    result = copy.deepcopy(model)
    services = result.setdefault("services", {})
    if (production or {}).get("mode") == "storage-only":
        for name in ("megaui-next", "megaui-collab", "website-db-init"):
            services.pop(name, None)
    production_keys = (
        "DATABASE_URL", "MEGA_DATABASE__URL", "MEGA_HTTP__PUBLIC_BASE_URL",
        "APP_BASE_URL", "BETTER_AUTH_URL", "S3_PUBLIC_URL",
        "BETTER_AUTH_TRUSTED_ORIGINS",
    )
    for spec in services.values():
        if not isinstance(spec, dict):
            continue
        environment = spec.get("environment")
        if not isinstance(environment, dict):
            continue
        for key in [
            k for k in list(environment)
            if "__EXTERNAL_" in k or k in production_keys
        ]:
            environment.pop(key, None)
    database = stand_ins["database"]
    objects = stand_ins["objects"]
    images = stand_ins.get("images") or {}
    ports = stand_ins.get("ports") or {}
    credentials = stand_ins.get("credentials") or {}
    local_obj_url = "http://" + str(objects["host"]) + ":" + str(objects["port"])
    mega2 = services.setdefault("mega2", {})
    environment = mega2.setdefault("environment", {})
    environment.update({
        "MEGA_DATABASE__HOST": "postgres",
        "MEGA_DATABASE__PORT": "5432",
        "MEGA_DATABASE__NAME": database["database"],
        "MEGA_DATABASE__SCHEMA": database["schema"],
        "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL": "http://rustfs:9000",
        "MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL": local_obj_url,
        "MEGA_STORAGE__HOST": "rustfs",
        "MEGA_STORAGE__PORT": "9000",
    })
    if credentials.get("database_password"):
        environment["MEGA_DATABASE__PASSWORD"] = credentials["database_password"]
        environment["MEGA_DATABASE__USER"] = credentials.get("database_user") or "dltest"
    if images.get("mega2"):
        mega2["image"] = images["mega2"]
    if ports.get("mega2"):
        mega2["ports"] = ["127.0.0.1:" + str(ports["mega2"]) + ":8000"]
    access = credentials.get("object_access_key") or "dltest"
    secret = credentials.get("object_secret_key") or access
    if "rustfs-init" not in services:
        services["rustfs-init"] = {
            "image": "rustfs/rc:v0.1.38",
            "depends_on": ["rustfs"],
            "entrypoint": [
                "/bin/sh", "-c",
                "/usr/bin/rc alias set local http://rustfs:9000 " + access + " " + secret
                + " && /usr/bin/rc mb --ignore-existing local/dltest && exec sleep infinity",
            ],
        }
    postgres = services.setdefault("postgres", {})
    if images.get("postgres"):
        postgres["image"] = images["postgres"]
    postgres_env = postgres.setdefault("environment", {})
    postgres_env.update({
        "POSTGRES_USER": credentials.get("database_user") or "dltest",
        "POSTGRES_PASSWORD": credentials.get("database_password") or "dltest",
        "POSTGRES_DB": database["database"],
    })
    if ports.get("postgres"):
        postgres["ports"] = ["127.0.0.1:" + str(ports["postgres"]) + ":5432"]
    postgres["volumes"] = [run_id + "-pg:/var/lib/postgresql"]
    rustfs = services.setdefault("rustfs", {})
    if images.get("rustfs"):
        rustfs["image"] = images["rustfs"]
    rustfs_env = rustfs.setdefault("environment", {})
    if credentials.get("object_access_key"):
        rustfs_env["RUSTFS_ACCESS_KEY"] = credentials["object_access_key"]
        rustfs_env["RUSTFS_SECRET_KEY"] = credentials.get("object_secret_key") or credentials["object_access_key"]
    if ports.get("rustfs"):
        rustfs["ports"] = ["127.0.0.1:" + str(ports["rustfs"]) + ":9000"]
    rustfs["volumes"] = [run_id + "-objects:/data"]
    if "megaui-next" in services and isinstance(services["megaui-next"], dict):
        web = services["megaui-next"]
        web_env = web.setdefault("environment", {})
        for key in ("APP_BASE_URL", "BETTER_AUTH_URL", "BETTER_AUTH_TRUSTED_ORIGINS", "S3_PUBLIC_URL"):
            web_env.pop(key, None)
        if images.get("megaui-next"):
            web["image"] = images["megaui-next"]
        if ports.get("web"):
            web["ports"] = ["127.0.0.1:" + str(ports["web"]) + ":3000"]
    for service in services.values():
        if isinstance(service, dict):
            service["networks"] = [run_id + "-net"]
    result["name"] = run_id
    result["volumes"] = {run_id + "-pg": {}, run_id + "-objects": {}}
    result["networks"] = {run_id + "-net": {"internal": False}}
    return result


def _no_published_ports(argv):
    """A Stage B helper argv must not publish a host port."""
    blocked = {"-p", "--publish", "--publish-all", "-P"}
    return [part for part in argv if part in blocked]


def stage_b_helper_plan(
    project,
    tx_id,
    pg_image,
    helper_image,
    env,
    *,
    pgdata=None,
    pg_env_file=None,
    helper_env_file=None,
    topology="builtin",
    helper_commands=None,
    pgdata_target="/var/lib/postgresql/data",
    external_network="bridge",
):
    """Isolated builtin migrator: detached ``--network none`` Postgres, helper joins it.

    The helper reaches Postgres at ``127.0.0.1:5432`` through
    ``--network container:``. The temporary cluster is data-backed and started
    detached. Secrets travel in mode-0600 env files, never as ``-e KEY=value``.
    No host port is published. ``PGOPTIONS`` is rejected so session options
    travel only inside a DSN ``options=`` query.
    """
    if not project or not tx_id or not helper_image or (topology == "builtin" and not pg_image):
        raise ValueError("Stage B helper plan is missing project, tx_id or image")
    if any(str(key) == "PGOPTIONS" for key in (env or {})):
        raise ValueError("PGOPTIONS is not permitted on a Stage B helper")
    if topology not in {"builtin", "external"}:
        raise ValueError("Stage B topology must be builtin or external")
    if external_network not in {"bridge", "host"}:
        raise ValueError("Stage B external network must be bridge or host")
    if not helper_env_file:
        raise ValueError("Stage B helper plan needs a helper env file")
    commands = list(helper_commands or [("helper", helper_image, [])])
    helper_names = []
    helper_argvs = []
    pg_name = "%s-stage-b-pg-%s" % (project, tx_id)
    pg_argv = []
    if topology == "builtin":
        if not pgdata or not pg_env_file:
            raise ValueError("Stage B helper plan needs PGDATA and env files")
        pg_argv = [
            "run", "-d",
            "--network", "none",
            "--name", pg_name,
            "--pull", "never",
            "--label", "mega2.project=%s" % project,
            "--label", "mega2.stage-b=%s" % tx_id,
            "-v", "%s:%s" % (pgdata, pgdata_target),
            "--env-file", str(pg_env_file),
            pg_image,
        ]
    for suffix, image, command in commands:
        helper_name = "%s-stage-b-%s-%s" % (project, suffix, tx_id)
        helper_argv = [
            "run", "--rm",
            "--name", helper_name,
            "--pull", "never",
            "--label", "mega2.project=%s" % project,
            "--label", "mega2.stage-b=%s" % tx_id,
            "--env-file", str(helper_env_file),
        ]
        if topology == "builtin":
            helper_argv[2:2] = ["--network", "container:%s" % pg_name]
        else:
            helper_argv[2:2] = ["--network", external_network]
        helper_argv.append(image)
        helper_argv.extend(str(part) for part in command)
        helper_names.append(helper_name)
        helper_argvs.append(helper_argv)
    published = _no_published_ports(pg_argv)
    for argv in helper_argvs:
        published.extend(_no_published_ports(argv))
    if published:
        raise ValueError("Stage B helper published a host port")
    names = ([pg_name] if topology == "builtin" else []) + helper_names
    return {
        "pg_name": pg_name if topology == "builtin" else None,
        "helper_name": helper_names[0],
        "pg_argv": pg_argv,
        "helper_argv": helper_argvs[0],
        "helper_argvs": helper_argvs,
        "connect": "127.0.0.1:5432" if topology == "builtin" else "external",
        "names": names,
        "env": dict(env or {}),
        "topology": topology,
        "pgdata": str(pgdata) if pgdata else None,
    }


def website_db_init_command():
    return ["/bin/sh", "-c", "exit 0"]


def _immutable_image(image):
    text = str(image or "")
    if text.startswith("sha256:") and len(text) > len("sha256:"):
        return text
    if "@sha256:" in text and not text.endswith(":latest"):
        return text
    raise ValueError("pinned image must be an immutable sha256 id or digest ref")


def render_update_pinned_override(pinned, website_bypass=False, website_image=None, include_website=False):
    """Render one Compose override block per service.

    ``website-db-init`` is emitted once. Storage-only layouts omit it.
    """
    pinned = dict(pinned or {})
    lines = ["services:"]
    website_done = False
    for name in sorted(pinned):
        entry = pinned[name]
        image = entry.get("image_id") if isinstance(entry, dict) else entry
        image = _immutable_image(image)
        lines.append("  %s:" % name)
        lines.append("    image: %s" % image)
        lines.append("    pull_policy: never")
        if website_bypass and include_website and name == "website-db-init":
            lines.append("    env_file: !override []")
            lines.append("    environment: !override {}")
            lines.append('    command: ["/bin/sh", "-c", "exit 0"]')
            website_done = True
    if website_bypass and include_website and not website_done:
        image = _immutable_image(website_image)
        lines.append("  website-db-init:")
        lines.append("    image: %s" % image)
        lines.append("    pull_policy: never")
        lines.append("    env_file: !override []")
        lines.append("    environment: !override {}")
        lines.append('    command: ["/bin/sh", "-c", "exit 0"]')
    return "\n".join(lines) + "\n"
if __name__ == "__main__":
    try:
        raise SystemExit(_cli(sys.argv[1:]))
    except ConfigError as exc:
        sys.stderr.write(json.dumps(exc.as_dict(), ensure_ascii=False, sort_keys=True) + "\n")
        raise SystemExit(2)
