"""Post-deploy test runner for deploy-local.sh.

`read-only` is the default mode. The matrix is derived from the effective
deploy-local configuration (`config_loader` / `deploy-state.json`) unless the
caller supplies an explicit test document. A non-tty stdin is never read
implicitly.
"""
from __future__ import annotations

import argparse
import importlib
import inspect
import json
import os
import re
import secrets
import signal
import sys
from dataclasses import dataclass
from pathlib import Path

MODES = ("read-only", "reversible-write", "full-disposable")
SUITES = {"read-only": "test_readonly", "reversible-write": "test_reversible", "full-disposable": "test_disposable"}
DEFAULT_MODE = "read-only"
NDJSON_VERSION = 1
NDJSON_STREAM = "deploy-local-test"
TEST_SCOPE_PREFIX = "dltest-"
POST_TEST_ENV = "MEGA2_POST_DEPLOY_TEST"
POST_TEST_OFF = frozenset({"off", "0", "false", "no"})
MODULE_FEATURES = ("traces", "oci", "artifacts", "ssh", "webhook", "gpg", "tokens", "web")
FEATURE_KEYS = {
    "traces": "traces.enabled",
    "oci": "oci.enabled",
    "artifacts": "artifacts.enabled",
    "ssh": "ssh.enabled",
}


class Refusal(ValueError):
    """Runner failure with a stable machine readable code."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


TestConfigError = Refusal


def new_run_id():
    """Return a unique identifier inside the dltest- namespace."""
    return TEST_SCOPE_PREFIX + secrets.token_hex(8)


def _suite(name):
    if __package__:
        return importlib.import_module(__package__ + "." + name)
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    return importlib.import_module(name)


def _as_bool(value, key):
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in ("true", "false", "1", "0", "yes", "no"):
        return value.strip().lower() in ("true", "1", "yes")
    raise TestConfigError("INVALID_INPUT", key + " must be a boolean")


def plan_from_config(document):
    """Normalize an explicit test document into a test plan."""
    if document is None:
        document = {}
    if not isinstance(document, dict):
        raise TestConfigError("INVALID_INPUT", "test configuration must be an object")
    mode = str(document.get("mode") or document.get("deploy_mode") or document.get("deployment.mode") or "megaui")
    if mode not in ("megaui", "storage-only"):
        raise TestConfigError("INVALID_DEPLOY_MODE", "unsupported deployment mode: " + mode)
    access = str(document.get("access") or document.get("access.scope") or "local")
    if access not in ("local", "external"):
        raise TestConfigError("INVALID_ACCESS", "unsupported access mode: " + access)
    raw_features = document.get("features") or {}
    if not isinstance(raw_features, dict):
        raise TestConfigError("INVALID_INPUT", "features must be an object")
    features = {}
    for name in MODULE_FEATURES:
        if name in raw_features:
            features[name] = _as_bool(raw_features.get(name), "features." + name)
        elif FEATURE_KEYS.get(name) in document:
            features[name] = _as_bool(document.get(FEATURE_KEYS[name]), FEATURE_KEYS[name])
        else:
            features[name] = False
    raw_targets = document.get("targets") or {}
    if not isinstance(raw_targets, dict):
        raise TestConfigError("INVALID_INPUT", "targets must be an object")
    targets = {k: str(v) for k, v in raw_targets.items() if v}
    if "core" not in targets:
        platform = str(document.get("platform") or document.get("deployment.platform") or "linux")
        port = document.get("ports.mega2_http")
        suite = _suite("test_readonly")
        targets["core"] = suite.default_core_target(platform, port)
    scope = document.get("test_scope") or {}
    if scope and not isinstance(scope, dict):
        raise TestConfigError("INVALID_INPUT", "test_scope must be an object")
    if isinstance(scope, dict) and "prefix" in scope and scope.get("prefix") == "":
        raise TestConfigError("INVALID_TEST_SCOPE", "empty test scope prefix is refused")
    prefix = str((scope or {}).get("prefix") or TEST_SCOPE_PREFIX)
    if not prefix.startswith(TEST_SCOPE_PREFIX):
        raise TestConfigError("INVALID_TEST_SCOPE", "test scope stays inside the dltest- namespace")
    auth = document.get("auth") or {}
    if not isinstance(auth, dict):
        raise TestConfigError("INVALID_INPUT", "auth must be an object")
    bearer = _bearer_from_values(document)
    if bearer and not auth.get("token"):
        auth = dict(auth)
        auth["token"] = bearer
    plan = {
        "mode": mode,
        "access": access,
        "features": features,
        "targets": targets,
        "scope_prefix": prefix,
        "auth": dict(auth),
        "ca_file": document.get("ca_file") or targets.get("ca_file"),
        "gateway_host": document.get("gateway_host") or targets.get("gateway_host"),
        "project": str(document.get("project") or document.get("deployment.project_name") or "mega2"),
        "platform": str(document.get("platform") or document.get("deployment.platform") or ""),
        "run_id": document.get("run_id"),
    }
    if document.get("state_dir"):
        plan["state_dir"] = str(document["state_dir"])
    database = document.get("database") or {}
    if database and not isinstance(database, dict):
        raise TestConfigError("INVALID_INPUT", "database must be an object")
    plan["database"] = dict(database) if isinstance(database, dict) else {}
    production = document.get("production") or {}
    if production and not isinstance(production, dict):
        raise TestConfigError("INVALID_INPUT", "production must be an object")
    plan["production"] = dict(production) if isinstance(production, dict) else {}
    ports = document.get("ports") or {}
    if ports and not isinstance(ports, dict):
        raise TestConfigError("INVALID_INPUT", "ports must be an object")
    plan["ports"] = dict(ports) if isinstance(ports, dict) else {}
    if document.get("public_url"):
        plan["public_url"] = document.get("public_url")
    if document.get("config_dir"):
        plan["config_dir"] = document.get("config_dir")
    if "snapshot" in document:
        plan["snapshot"] = document["snapshot"]
    return plan


def _bearer_from_values(values):
    """Approved bearer: deployment push token or an explicit traces bearer.

    A missing credential stays empty. The traces case then refuses before HTTP.
    """
    if not isinstance(values, dict):
        return ""
    for key in ("secrets.push_token", "traces.bearer"):
        raw = values.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def plan_from_effective(values, extra=None):
    """Build a plan from config_loader effective values."""
    values = dict(values or {})
    document = {
        "deployment.mode": values.get("deployment.mode") or "megaui",
        "access.scope": values.get("access.scope") or "local",
        "deployment.platform": values.get("deployment.platform") or "linux",
        "deployment.project_name": values.get("deployment.project_name") or "mega2",
        "ports.mega2_http": values.get("ports.mega2_http"),
        "features": {
            "traces": values.get("traces.enabled", False),
            "oci": values.get("oci.enabled", False),
            "artifacts": values.get("artifacts.enabled", values.get("features.artifacts_enabled", False)),
            "ssh": values.get("ssh.enabled", False),
        },
        "targets": {},
    }
    platform = document["deployment.platform"]
    port = values.get("ports.mega2_http")
    if platform == "linux" and not values.get("_port_explicit"):
        # Linux mega2 listens on host network port 8000. The schema default 9000
        # is the macOS published port and must not be used for a Linux target.
        port = 8000
    elif port is None:
        port = 9000 if platform == "macos" else 8000
    # The read-only suite runs on the deploy host and uses the loopback listener,
    # matching the installer health check. A derived public hostname is not the
    # local probe target.
    suite = _suite("test_readonly")
    document["targets"]["core"] = suite.default_core_target(platform, port)
    bearer = _bearer_from_values(values)
    if bearer:
        document["auth"] = {"token": bearer}
    if document["access.scope"] == "external":
        bind = str(values.get("access.bind_ip") or "").strip()
        domain = str(values.get("access.domain") or "").strip()
        if bind or domain:
            connect_host = "127.0.0.1" if bind in ("", "0.0.0.0") else bind
            document["gateway_host"] = connect_host
            if domain:
                document["targets"]["gateway_sni"] = domain
                document["targets"]["gateway_host_header"] = domain
        gw_web = (
            values.get("ports.gateway_web")
            if (document["deployment.mode"] != "storage-only" or values.get("_gw_web_explicit"))
            else (values.get("ports.gateway_git") or values.get("ports.gateway_web"))
        )
        if gw_web:
            document["targets"]["gateway_web"] = int(gw_web)
        gw_obj = values.get("ports.gateway_object")
        if gw_obj:
            document["targets"]["gateway_object"] = int(gw_obj)
        ca_file = values.get("_post_deploy_ca_file")
        if ca_file:
            document["ca_file"] = str(ca_file)
    if extra:
        document.update(extra)
    return plan_from_config(document)


def load_effective_values(environ=None, config_path=None):
    """Read deploy-state.json through config_loader. Missing state uses defaults."""
    environ = os.environ if environ is None else environ
    here = Path(__file__).resolve().parent
    scripts_root = str(here.parents[1])
    if scripts_root not in sys.path:
        sys.path.insert(0, scripts_root)
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    import config_loader

    saved = None
    try:
        candidate = config_loader.resolve_saved_state_path(environ=environ, config_path=config_path)
        if config_loader.saved_state_exists(candidate, environ=environ):
            saved = candidate
    except Exception as exc:
        raise TestConfigError("INVALID_INPUT", "effective state could not be resolved: " + str(exc)) from exc
    try:
        load_kwargs = {
            "saved_path": saved,
            "environ": environ,
            "config_path": config_path,
        }
        try:
            if "require_external_secrets" in inspect.signature(config_loader.load_state).parameters:
                load_kwargs["require_external_secrets"] = False
        except (TypeError, ValueError):
            pass
        state = config_loader.load_state(**load_kwargs)
    except Exception as exc:
        raise TestConfigError("INVALID_INPUT", "effective configuration is invalid: " + str(exc)) from exc
    values = dict(state.get("values") or {})
    provenance = state.get("provenance") or {}
    if provenance.get("ports.mega2_http") not in (None, "default"):
        values["_port_explicit"] = True
    env_project = str((environ or {}).get("PROJECT") or "").strip()
    if env_project and provenance.get("deployment.project_name") in (None, "default"):
        values["deployment.project_name"] = env_project
    env_port = str((environ or {}).get("DL_POST_DEPLOY_PORT_MEGA2") or "").strip()
    if env_port.isdigit():
        parsed_port = int(env_port)
        if 1 <= parsed_port <= 65535:
            values["ports.mega2_http"] = parsed_port
            values["_port_explicit"] = True
    env_mode = str((environ or {}).get("DL_POST_DEPLOY_MODE") or "").strip()
    if env_mode in ("storage", "storage-only"):
        values["deployment.mode"] = "storage-only"
    elif env_mode == "megaui":
        values["deployment.mode"] = "megaui"
    env_platform = str((environ or {}).get("DL_POST_DEPLOY_PLATFORM") or "").strip()
    if env_platform in ("linux", "macos"):
        values["deployment.platform"] = env_platform
    env_access = str((environ or {}).get("DL_POST_DEPLOY_ACCESS") or "").strip()
    if env_access in ("local", "external"):
        values["access.scope"] = env_access
    env_oci = str((environ or {}).get("DL_POST_DEPLOY_OCI") or "").strip()
    if env_oci in ("true", "false"):
        values["oci.enabled"] = (env_oci == "true")
    env_artifacts = str((environ or {}).get("DL_POST_DEPLOY_ARTIFACTS") or "").strip()
    if env_artifacts in ("true", "false"):
        values["artifacts.enabled"] = (env_artifacts == "true")
    env_bind = str((environ or {}).get("DL_POST_DEPLOY_BIND_IP") or "").strip()
    if env_bind:
        values["access.bind_ip"] = env_bind
    env_domain = str((environ or {}).get("DL_POST_DEPLOY_DOMAIN") or "").strip()
    if env_domain:
        values["access.domain"] = env_domain
    for env_key, val_key in (
        ("DL_POST_DEPLOY_GW_WEB", "ports.gateway_web"),
        ("DL_POST_DEPLOY_GW_GIT", "ports.gateway_git"),
        ("DL_POST_DEPLOY_GW_S3", "ports.gateway_object"),
    ):
        raw_gw = str((environ or {}).get(env_key) or "").strip()
        if raw_gw.isdigit():
            parsed_gw = int(raw_gw)
            if 1 <= parsed_gw <= 65535:
                values[val_key] = parsed_gw
                if env_key == "DL_POST_DEPLOY_GW_WEB":
                    values["_gw_web_explicit"] = True
    env_ca = str((environ or {}).get("DL_POST_DEPLOY_CA_FILE") or "").strip()
    if env_ca:
        values["_post_deploy_ca_file"] = env_ca
    env_tok_file = str((environ or {}).get("DL_POST_DEPLOY_PUSH_TOKEN_FILE") or "").strip()
    if env_tok_file and not _bearer_from_values(values):
        tok_path = Path(env_tok_file)
        if tok_path.is_file() and not tok_path.is_symlink():
            try:
                tok_val = tok_path.read_text(encoding="utf-8").strip()
            except OSError:
                tok_val = ""
            if tok_val:
                values["secrets.push_token"] = tok_val
    bearer = str((environ or {}).get("MEGA2_TRACES_BEARER") or "").strip()
    if bearer and not _bearer_from_values(values):
        values["traces.bearer"] = bearer
    return values


def plan_view(plan):
    return {
        "mode": plan["mode"],
        "access": plan["access"],
        "features": dict(plan["features"]),
        "scope_prefix": plan["scope_prefix"],
        "project": plan["project"],
        "targets": sorted(plan["targets"]),
        "auth": sorted(plan["auth"]),
        "core": plan["targets"].get("core"),
    }


@dataclass(frozen=True)
class CaseResult:
    case: str
    group: str
    module: str
    status: str
    reason: str = ""
    detail: str = ""

    def line(self):
        if self.status == "skip":
            return "SKIP(" + (self.reason or "module-disabled") + ") " + self.case
        if self.status == "pass":
            return "ok " + self.case
        return ("not ok " + self.case + " " + self.detail).rstrip()

    def as_dict(self):
        row = {"case": self.case, "group": self.group, "module": self.module, "status": self.status}
        if self.reason:
            row["reason"] = self.reason
        if self.detail:
            row["detail"] = self.detail
        return row


def suite_cases(plan, mode):
    module = SUITES.get(mode)
    if module is None:
        raise TestConfigError("INVALID_MODE", "unsupported test mode: " + str(mode))
    return _suite(module).cases(plan)


def matrix(plan, mode):
    rows = []
    counts = {"run": 0, "SKIP": 0}
    for entry in suite_cases(plan, mode):
        row = {
            "case": entry.case,
            "group": entry.group,
            "module": entry.module,
            "title": entry.title,
        }
        if entry.skip_reason:
            row["decision"] = "SKIP"
            row["reason"] = entry.skip_reason
        else:
            row["decision"] = "run"
        counts[row["decision"]] += 1
        rows.append(row)
    return {
        "mode": mode,
        "dryRun": True,
        "plan": plan_view(plan),
        "cases": rows,
        "counts": counts,
    }


def summarize(results, mode):
    counts = {"pass": 0, "fail": 0, "skipped": 0, "manual": 0}
    for item in results:
        if item.status == "pass":
            counts["pass"] += 1
        elif item.status == "fail":
            counts["fail"] += 1
        elif item.status == "manual":
            counts["manual"] += 1
        else:
            counts["skipped"] += 1
    if counts["fail"]:
        status = "fail"
    elif counts["manual"]:
        status = "incomplete"
    else:
        status = "pass"
    return {
        "mode": mode,
        "status": status,
        "counts": counts,
        "cases": [item.as_dict() for item in results],
        "skipped": [{"case": item.case, "reason": item.reason} for item in results if item.status == "skip"],
    }


def _suite_secrets(plan):
    secrets_ = []
    auth = plan.get("auth") or {}
    for key in ("token", "bearer", "cookie", "authorization"):
        value = auth.get(key)
        if isinstance(value, str) and value:
            secrets_.append(value)
            if key == "authorization" and value.lower().startswith("bearer "):
                secrets_.append(value[7:].strip())
    try:
        suite = _suite("test_reversible")
        secrets_.extend(suite.active_secrets())
        redactor = suite.redact
    except Exception:  # noqa: BLE001 - read-only runs have no reversible suite
        redactor = None
    return secrets_, redactor


def _safe_text(text, plan):
    secrets_, redactor = _suite_secrets(plan)
    raw = re.sub(r"(?i)\b(password|secret|token|authorization|cookie)\s*[:=]\s*.*", r"\1=<redacted>", str(text))
    if redactor is not None:
        return redactor(raw, secrets_)
    out = raw
    for secret in secrets_:
        if secret:
            out = out.replace(secret, "<redacted>")
    return out


def result_events(summary, run_id):
    """Structured per-case events plus the closing summary event."""
    for row in summary["cases"]:
        payload = {"run_id": run_id, "case": row["case"], "group": row["group"], "status": row["status"]}
        if row.get("reason"):
            payload["reason"] = row["reason"]
        if row.get("detail"):
            payload["detail"] = row["detail"]
        yield "test.result", payload
    yield "test.summary", {
        "run_id": run_id,
        "mode": summary["mode"],
        "status": summary["status"],
        "counts": summary["counts"],
    }


def _operational_report_row(entry, outcome, status, reason=""):
    if entry.case not in getattr(_suite("test_reversible"), "OPERATIONAL_CASES", ()):
        return None
    suite = _suite("test_reversible")
    if status == "skip":
        return suite.report_entry(entry.module, entry.case, "SKIP", reason or entry.skip_reason)
    asset = None
    state = None
    detail = reason
    if isinstance(outcome, dict):
        asset = outcome.get("asset") or outcome.get("name")
        state = outcome.get("state")
        detail = str(outcome.get("reason") or reason or "")
    if not asset:
        asset = entry.case
    if status == "fail":
        public = suite.UNVERIFIED_MANUAL_CHECK
        if state == suite.RESIDUE_DETECTED:
            public = suite.UNVERIFIED_MANUAL_CHECK
            detail = detail or suite.RESIDUE_DETECTED
        return suite.report_entry(entry.module, asset, public, detail or "case-failed")
    if state == suite.VERIFIED_ABSENT:
        return suite.report_entry(entry.module, asset, suite.VERIFIED_ABSENT, detail)
    if state == "SKIP":
        return suite.report_entry(entry.module, asset, "SKIP", detail)
    return suite.report_entry(entry.module, asset, suite.UNVERIFIED_MANUAL_CHECK, detail or "unverified")


def urllib_transport_factory(plan):
    """Use the same HTTP client and route-specific headers as cleanup."""
    return default_transport(plan)


def residue_verdict(keep_test_data, removed=()):
    return _suite("test_reversible").residue_verdict(keep_test_data, removed)


def run_mode(plan, mode, *, dry_run=False, transport=None, stream=None, on_result=None, keep_test_data=False):
    if mode not in MODES:
        raise TestConfigError("INVALID_MODE", "unsupported test mode: " + str(mode))
    plan.pop("_git_advertisement", None)
    plan.pop("_git_snapshot_pair", None)
    if dry_run:
        return matrix(plan, mode)
    if mode == "full-disposable":
        return _suite("test_disposable").execute(plan, dry_run=False, transport=transport, stream=stream)
    if mode == "reversible-write":
        suite_flags = _suite("test_reversible")
        suite_flags.KEEP_TEST_DATA = bool(keep_test_data)
        suite_flags._RUN_KEYS.clear()
    suite = _suite(SUITES[mode])
    baseline = None
    bracket_error = None
    previous_signals = None
    if mode == "reversible-write" and transport is not None:
        root = suite.default_intent_root(plan)
        deleter = suite.resource_deleter(plan, transport)
        if deleter is not None:
            _cleanup, previous_signals = install_signal_cleanup(root, deleter, plan=plan)
    if hasattr(suite, "before_run"):
        try:
            baseline = suite.before_run(plan, transport)
        except Exception as exc:  # noqa: BLE001
            bracket_error = str(exc) or exc.__class__.__name__
    results = []
    report_rows = []
    residue = 0
    ignored = 0
    try:
        if bracket_error:
            item = CaseResult("suite.reconcile", "scope.rows", "core", "fail", detail=bracket_error)
            results.append(item)
            if on_result is not None:
                on_result(item)
            summary = summarize(results, mode)
            summary["ignored"] = 0
            if stream is not None:
                for item in results:
                    stream.write(_safe_text(item.line(), plan) + "\n")
                stream.write("# ignored 0 foreign row(s)\n")
            return summary
        for entry in suite_cases(plan, mode):
            if getattr(entry, "fixture", False):
                continue
            if entry.skip_reason:
                item = CaseResult(entry.case, entry.group, entry.module, "skip", entry.skip_reason)
                results.append(item)
                if mode == "reversible-write":
                    row = _operational_report_row(entry, None, "skip", entry.skip_reason)
                    if row is not None:
                        report_rows.append(row)
                if on_result is not None:
                    on_result(item)
                continue
            try:
                outcome = entry.run(plan, transport)
            except Exception as exc:  # noqa: BLE001
                detail = _safe_text(str(exc) or exc.__class__.__name__, plan)
                ignored = max(ignored, int(getattr(exc, "ignored", 0) or 0))
                item = CaseResult(entry.case, entry.group, entry.module, "fail", detail=detail)
                results.append(item)
                if mode == "reversible-write":
                    row = _operational_report_row(entry, None, "fail", detail)
                    if row is not None:
                        report_rows.append(row)
                if on_result is not None:
                    on_result(item)
            else:
                if isinstance(outcome, dict) and "ignored" in outcome:
                    ignored = max(ignored, int(outcome.get("ignored") or 0))
                state = outcome.get("state") if isinstance(outcome, dict) else None
                reason = str(outcome.get("reason") or "") if isinstance(outcome, dict) else ""
                if state == "RESIDUE_DETECTED":
                    residue += 1
                    item = CaseResult(entry.case, entry.group, entry.module, "fail",
                                      "RESIDUE_DETECTED", detail=reason or "RESIDUE_DETECTED")
                elif state == "UNVERIFIED_MANUAL_CHECK":
                    item = CaseResult(entry.case, entry.group, entry.module, "manual",
                                      reason or "UNVERIFIED_MANUAL_CHECK", detail=reason)
                else:
                    item = CaseResult(entry.case, entry.group, entry.module, "pass")
                results.append(item)
                if mode == "reversible-write":
                    row = _operational_report_row(entry, outcome, item.status, reason)
                    if row is not None:
                        report_rows.append(row)
                if on_result is not None:
                    on_result(item)
        if baseline is not None and hasattr(suite, "after_run"):
            try:
                finished = suite.after_run(plan, transport, baseline)
                if isinstance(finished, dict) and "ignored" in finished:
                    ignored = max(ignored, int(finished.get("ignored") or 0))
                item = CaseResult("suite.reconcile", "scope.rows", "core", "pass")
                results.append(item)
                if on_result is not None:
                    on_result(item)
            except Exception as exc:  # noqa: BLE001
                detail = _safe_text(str(exc) or exc.__class__.__name__, plan)
                ignored = max(ignored, int(getattr(exc, "ignored", 0) or 0))
                item = CaseResult("suite.reconcile", "scope.rows", "core", "fail", detail=detail)
                results.append(item)
                if on_result is not None:
                    on_result(item)
        elif bracket_error:
            item = CaseResult("suite.reconcile", "scope.rows", "core", "fail", detail=bracket_error)
            results.append(item)
            if on_result is not None:
                on_result(item)
        summary = summarize(results, mode)
        summary["ignored"] = ignored
        if mode == "reversible-write":
            summary["report"] = report_rows
            summary["report_counts"] = {
                "VERIFIED_ABSENT": sum(1 for row in report_rows if row["state"] == "VERIFIED_ABSENT"),
                "SKIP": sum(1 for row in report_rows if row["state"] == "SKIP"),
                "UNVERIFIED_MANUAL_CHECK": sum(1 for row in report_rows if row["state"] == "UNVERIFIED_MANUAL_CHECK"),
            }
            summary["residue"] = residue
            if residue:
                summary["status"] = "fail"
                summary["counts"]["fail"] = max(int(summary["counts"].get("fail") or 0), 1)
            if keep_test_data:
                summary["residue"] = residue_verdict(True)
                summary["status"] = "incomplete"
                summary["residue"]["zero_residue_claim"] = False
        if stream is not None:
            for item in results:
                stream.write(_safe_text(item.line(), plan) + "\n")
            stream.write("# ignored " + str(ignored) + " foreign row(s)\n")
        return summary
    finally:
        if previous_signals is not None:
            restore_signal_handlers(previous_signals)


def parse_args(argv):
    argv = list(argv)
    for index, token in enumerate(argv):
        if token == "--mode" and index + 1 < len(argv) and argv[index + 1] not in MODES:
            raise TestConfigError("INVALID_MODE", "unsupported test mode: " + str(argv[index + 1]))
        if token.startswith("--mode=") and token.split("=", 1)[1] not in MODES:
            raise TestConfigError("INVALID_MODE", "unsupported test mode: " + token.split("=", 1)[1])
    parser = argparse.ArgumentParser(prog="deploy-local.sh test", add_help=True)
    parser.add_argument("--mode", default=DEFAULT_MODE, choices=MODES)
    parser.add_argument("--config", default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--post-deploy", action="store_true")
    parser.add_argument("--skip-post-test", action="store_true")
    parser.add_argument("--events", default=None)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--keep-test-data", action="store_true")
    parser.add_argument("--signal-cleanup", default=None)
    parser.add_argument("--signal-name", default=None)
    return parser.parse_args(argv)


def default_transport(plan):
    """Production HTTP transport used by signal cleanup when no factory is injected."""
    import ssl
    import urllib.error
    import urllib.request

    ca_file = (plan or {}).get("ca_file")
    context = ssl.create_default_context(cafile=str(ca_file)) if ca_file else None
    timeout = float((plan.get("targets") or {}).get("timeout") or 15)

    def http(method, url, headers, body):
        request = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
        try:
            with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
                return {
                    "status": int(response.status),
                    "headers": dict(response.headers.items()),
                    "body": response.read(),
                }
        except urllib.error.HTTPError as exc:
            try:
                raw_headers = dict(exc.headers.items()) if exc.headers is not None else {}
                return {"status": int(exc.code), "headers": raw_headers, "body": exc.read()}
            finally:
                exc.close()

    return http


def install_signal_cleanup(intent_root, deleter, signals_=("SIGINT", "SIGTERM"), plan=None):
    """Replay pending dltest- assets. Defer the replay until the journal lock is free."""
    suite = _suite("test_reversible")
    previous = {}

    def replay(signal_name):
        log = suite.IntentLog(intent_root)
        return suite.SignalCleanup(log, deleter, plan=plan).cleanup(signal_name)

    def handler(signum, _frame):
        name = signal.Signals(signum).name
        if suite.intent_in_critical() or suite._PENDING_SIGNAL.get("busy"):
            suite._PENDING_SIGNAL["name"] = name
            return
        suite._PENDING_SIGNAL["busy"] = True
        try:
            result = replay(name)
            if result["unresolved"]:
                print("Signal cleanup requires manual checks for", len(result["unresolved"]),
                      "unresolved asset(s) in the intent journal", file=sys.stderr)
        finally:
            suite._PENDING_SIGNAL["busy"] = False
            suite._PENDING_SIGNAL["name"] = None
        raise SystemExit(128 + int(signum))

    def drain(name):
        number = getattr(signal, name, signal.SIGINT)
        handler(number, None)

    suite._PENDING_SIGNAL["callback"] = drain
    for name in signals_:
        number = getattr(signal, name)
        previous[number] = signal.signal(number, handler)
    return replay, previous


def restore_signal_handlers(previous):
    suite = None
    try:
        suite = _suite("test_reversible")
        suite._PENDING_SIGNAL["callback"] = None
        suite._PENDING_SIGNAL["name"] = None
        suite._PENDING_SIGNAL["busy"] = False
    except Exception:  # noqa: BLE001 - restore must still put the previous handlers back
        suite = None
    for number, handler in previous.items():
        signal.signal(number, handler)


def _context_path(intent_root):
    return Path(intent_root) / "run-context.json"


def _load_run_context(intent_root):
    path = _context_path(intent_root)
    if path.is_symlink() or not path.is_file():
        return None
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        handle = os.open(str(path), flags)
    except OSError:
        return None
    try:
        raw = os.read(handle, 1024 * 1024)
    finally:
        os.close(handle)
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(document, dict):
        return None
    return document


def write_run_context(intent_root, plan):
    """Publish private run context without the bearer token."""
    suite = _suite("test_reversible")
    log = suite.IntentLog(intent_root)
    log.prepare()
    path = _context_path(intent_root)
    if path.is_symlink():
        raise TestConfigError("CONTEXT_UNSAFE_PATH", "run context must not be a symlink")
    existing = _load_run_context(intent_root)
    payload = {
        "run_id": plan.get("run_id"),
        "mode": plan.get("mode"),
        "project": plan.get("project"),
        "account": str((plan.get("auth") or {}).get("user_id") or ""),
        "target": str((plan.get("targets") or {}).get("core") or ""),
        "features": dict(plan.get("features") or {}),
        "targets": {key: value for key, value in dict(plan.get("targets") or {}).items() if key != "token"},
        "database": dict(plan.get("database") or {}),
    }
    if existing is not None:
        pending = suite.SignalCleanup(log, None).pending()
        if pending:
            for key in ("run_id", "project", "account", "target"):
                if existing.get(key) not in (None, "") and payload.get(key) not in (None, "") and existing.get(key) != payload.get(key):
                    raise TestConfigError("CONTEXT_CONFLICT", "run context belongs to a different run")
    tmp = path.with_name("run-context.json.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    handle = os.open(str(tmp), flags, 0o600)
    try:
        os.write(handle, (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8"))
        os.fsync(handle)
    finally:
        os.close(handle)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    return path


def signal_cleanup_cli(args, out, *, transport_factory=None, stdin=None, environ=None):
    """Re-delete pending dltest- assets. A missing deleter never claims success."""
    suite = _suite("test_reversible")
    root = args.signal_cleanup
    if root:
        log = suite.IntentLog(root)
        try:
            log.prepare()
        except suite.ModeGateError as exc:
            out.write(json.dumps({"error": {"code": exc.code, "message": exc.message}}) + "\n")
            return 2
    try:
        plan = resolve_plan(args, stdin, environ)
    except (TestConfigError, OSError, ValueError, json.JSONDecodeError):
        plan = {
            "mode": "megaui",
            "access": "local",
            "features": {},
            "targets": {"core": "", "intent_root": root or ""},
            "auth": {},
            "project": "",
            "state_dir": args.state_dir or root or "",
        }
    if not getattr(args, "run_id", None):
        plan.pop("run_id", None)
    else:
        plan["enforce_run_id"] = True
    if not root:
        root = suite.default_intent_root(plan)
    if args.state_dir and not (plan.get("targets") or {}).get("intent_root"):
        targets = dict(plan.get("targets") or {})
        targets["intent_root"] = str(args.state_dir)
        plan["targets"] = targets
        plan["state_dir"] = str(args.state_dir)
    log = suite.IntentLog(root)
    try:
        log.prepare()
        pending = suite.SignalCleanup(log, None, plan=plan).pending()
    except suite.ModeGateError as exc:
        out.write(json.dumps({"error": {"code": exc.code, "message": exc.message}}) + "\n")
        return 2
    transport = None
    if transport_factory is not None:
        transport = transport_factory(plan)
    else:
        transport = default_transport(plan)
    deleter = suite.resource_deleter(plan, transport)
    report = suite.SignalCleanup(log, deleter, plan=plan).cleanup(args.signal_name or "MANUAL")
    unresolved = report.get("unresolved") or []
    remaining = report.get("remaining") or []
    payload = {
        "pending": [entry.get("asset") for entry in pending],
        "deleted": report.get("removed") or [],
        "unresolved": unresolved,
        "remaining": remaining,
        "report": report,
    }
    out.write(json.dumps(payload, sort_keys=True) + "\n")
    if deleter is None or unresolved or remaining:
        return 2
    return 0


def load_document(path, stdin=None):
    """Read an explicit document. Implicit non-tty stdin is not consumed."""
    if path:
        text = Path(path).read_text(encoding="utf-8")
        if not text.strip():
            return {}
        return json.loads(text)
    if stdin is None:
        return {}
    text = stdin.read()
    return json.loads(text) if text.strip() else {}


def _looks_like_deploy_config(document):
    """Deployment inputs, including nested JSON, are not test documents."""
    if not isinstance(document, dict):
        return False
    if any(key in document for key in ("schema_version", "values", "deployment.mode", "traces.enabled")):
        return True
    deployment = document.get("deployment")
    if isinstance(deployment, dict):
        return True
    if isinstance(document.get("ports"), dict) or isinstance(document.get("traces"), dict):
        return True
    if isinstance(document.get("ssh"), dict):
        return True
    return False


def _attach_snapshot(plan, values, environ):
    if plan.get("snapshot") is not None:
        return plan
    suite = _suite("test_readonly")
    plan["snapshot"] = suite.snapshot_from_effective(values, environ)
    return plan


def resolve_plan(args, stdin=None, environ=None):
    """Deployment files go through config_loader. Test documents stay explicit.

    A non-tty stdin is not read unless the caller passed it in as a document.
    """
    values = None
    if args.config:
        suffix = Path(args.config).suffix.lower()
        if suffix == ".json":
            document = load_document(args.config, None)
            if _looks_like_deploy_config(document):
                values = load_effective_values(environ=environ, config_path=args.config)
                plan = plan_from_effective(values)
            else:
                plan = plan_from_config(document)
        else:
            values = load_effective_values(environ=environ, config_path=args.config)
            plan = plan_from_effective(values)
    elif stdin is not None:
        document = load_document(None, stdin)
        if document:
            plan = plan_from_config(document)
        else:
            values = load_effective_values(environ=environ)
            plan = plan_from_effective(values)
    else:
        values = load_effective_values(environ=environ)
        plan = plan_from_effective(values)
    if not args.dry_run and plan.get("snapshot") is None:
        if values is None:
            try:
                values = load_effective_values(environ=environ)
            except TestConfigError:
                values = None
        if values is not None:
            _attach_snapshot(plan, values, environ)
    elif values is not None:
        _attach_snapshot(plan, values, environ)
    if args.run_id:
        if not str(args.run_id).startswith(TEST_SCOPE_PREFIX):
            raise TestConfigError("INVALID_TEST_SCOPE", "run id stays inside the dltest- namespace")
        plan["run_id"] = args.run_id
    elif not plan.get("run_id"):
        plan["run_id"] = new_run_id()
    if not plan.get("config_dir"):
        if args.config:
            plan["config_dir"] = str(Path(args.config).expanduser().resolve().parent)
        else:
            try:
                here = Path(__file__).resolve().parent
                scripts_root = str(here.parents[1])
                if scripts_root not in sys.path:
                    sys.path.insert(0, scripts_root)
                import config_loader
                candidate = config_loader.resolve_saved_state_path(environ=environ, config_path=args.config)
                if candidate:
                    plan["config_dir"] = str(Path(candidate).expanduser().resolve().parent)
            except Exception:
                pass
    production = dict(plan.get("production") or {})
    if plan.get("config_dir") and not production.get("config_dir"):
        production["config_dir"] = plan["config_dir"]
        plan["production"] = production
    return plan


def main(argv=None, *, transport_factory=None, stdin=None, stdout=None, environ=None):
    try:
        args = parse_args(list(sys.argv[1:] if argv is None else argv))
    except TestConfigError as exc:
        out = stdout if stdout is not None else sys.stdout
        out.write(json.dumps({"error": {"code": exc.code, "message": exc.message}}) + "\n")
        return 2
    except SystemExit as exc:
        return int(exc.code or 2)
    out = stdout if stdout is not None else sys.stdout
    if getattr(args, "keep_test_data", False) and (
        args.mode != "reversible-write" or args.dry_run or args.post_deploy or args.signal_cleanup
    ):
        out.write(json.dumps({"error": {"code": "UNKNOWN_ARGUMENT",
                                        "message": "The argument is not registered."}}) + "\n")
        return 2
    if getattr(args, "signal_cleanup", None) is not None:
        if args.dry_run or args.post_deploy:
            out.write(json.dumps({"error": {"code": "CONFLICTING_ARGUMENT", "message": "Cleanup is a separate operation."}}) + "\n")
            return 2
        try:
            return signal_cleanup_cli(
                args, out, transport_factory=transport_factory, stdin=stdin, environ=environ,
            )
        except TestConfigError as exc:
            out.write(json.dumps({"error": {"code": exc.code, "message": exc.message}}) + "\n")
            return 2
        except ValueError as exc:
            code = getattr(exc, "code", None) or "INVALID_INPUT"
            out.write(json.dumps({"error": {"code": code, "message": str(exc)}}) + "\n")
            return 2
        except (OSError, json.JSONDecodeError) as exc:
            out.write(json.dumps({"error": {"code": "INVALID_INPUT", "message": str(exc)}}) + "\n")
            return 2
    try:
        if args.post_deploy and args.dry_run:
            raise TestConfigError("CONFLICTING_ARGUMENT", "--post-deploy and --dry-run cannot be combined")
        if args.skip_post_test and not args.post_deploy:
            raise TestConfigError("CONFLICTING_ARGUMENT", "--skip-post-test requires --post-deploy")
        if args.mode == "reversible-write" and not args.dry_run:
            _suite("test_reversible").cli_gate()
        plan = resolve_plan(args, stdin, environ)
        if args.state_dir:
            plan["state_dir"] = args.state_dir
        if args.post_deploy:
            return post_deploy_cli(args, plan, out, transport_factory, environ=environ)
        if transport_factory and not args.dry_run:
            transport = transport_factory(plan)
        elif args.mode == "reversible-write" and not args.dry_run:
            transport = urllib_transport_factory(plan)
        else:
            transport = None
        if args.mode == "reversible-write" and not args.dry_run:
            intent_root = _suite("test_reversible").default_intent_root(plan)
            write_run_context(intent_root, plan)
        summary = run_mode(plan, args.mode, dry_run=args.dry_run, transport=transport,
                           stream=None if args.json else out,
                           keep_test_data=bool(getattr(args, "keep_test_data", False)))
    except TestConfigError as exc:
        out.write(json.dumps({"error": {"code": exc.code, "message": exc.message}}) + "\n")
        return 2
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        out.write(json.dumps({"error": {"code": getattr(exc, "code", "INVALID_INPUT"), "message": str(exc)}}) + "\n")
        return 2
    if args.json:
        out.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    elif args.dry_run:
        out.write(format_dry_run(summary))
    if args.keep_test_data and not args.json:
        out.write("residue: " + summary["residue"]["state"] + "\n")
    kept = isinstance(summary.get("residue"), dict) and not summary["residue"]["zero_residue_claim"]
    if kept:
        return 1
    if summary.get("counts", {}).get("fail") or summary.get("status") == "fail":
        return 1
    if summary.get("status") == "incomplete" or summary.get("counts", {}).get("manual"):
        return 1
    return 0


def format_dry_run(summary):
    """Human preview. Plain --dry-run must not be silent."""
    lines = ["mode=" + str(summary.get("mode") or DEFAULT_MODE)]
    for row in summary.get("cases") or []:
        if row.get("decision") == "SKIP":
            lines.append("SKIP(" + str(row.get("reason") or "module-disabled") + ") " + row["case"])
        else:
            lines.append("run " + row["case"])
    return "\n".join(lines) + "\n"


def post_test_disabled(skip_flag=False, env=None):
    env = os.environ if env is None else env
    if skip_flag:
        return True
    if str(env.get("SKIP_POST_TEST") or "").strip() == "1":
        return True
    return str(env.get(POST_TEST_ENV, "")).strip().lower() in POST_TEST_OFF


class PostDeployBus:
    """NDJSON v1 writer for post-deploy results.

    The deployment EventBus constructor depends on a secrets redactor that this
    tree does not ship, and events.py is outside the DL-56 write set. Records
    still use the NDJSON v1 field set: schema_version, seq, ts, run_id, phase,
    event, status, and message.
    """

    def __init__(self, *, events_path=None, stdout=None, run_id=None):
        self.stdout = sys.stdout if stdout is None else stdout
        self.run_id = run_id or new_run_id()
        self.seq = 0
        self.records = []
        self._handle = None
        if events_path:
            path = Path(events_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = open(path, "a", encoding="utf-8")

    def emit(self, *, phase, event, status, message, **extra):
        self.seq += 1
        record = {
            "schema_version": 1,
            "seq": self.seq,
            "ts": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "run_id": self.run_id,
            "phase": phase,
            "event": event,
            "status": status,
            "message": message,
        }
        for key, value in extra.items():
            if isinstance(value, bool):
                continue
            record[key] = value
        self.records.append(record)
        line = json.dumps(record, sort_keys=True) + "\n"
        self.stdout.write(line)
        self.stdout.flush()
        if self._handle is not None:
            self._handle.write(line)
            self._handle.flush()
        return record

    def close(self):
        if self._handle is not None:
            self._handle.close()
            self._handle = None


def open_event_bus(*, events_path=None, stdout=None, run_id=None):
    """Open the NDJSON v1 bus used by the post-deploy hook."""
    return PostDeployBus(events_path=events_path, stdout=stdout, run_id=run_id)


def _publish_result(bus, item):
    extra = {"case": item.case, "group": item.group, "module": item.module}
    if item.reason:
        extra["reason"] = item.reason
    if item.detail:
        extra["detail"] = item.detail
    bus.emit(
        phase="post-deploy",
        event="test.result",
        status=item.status,
        message=item.case,
        **extra,
    )


def _suite_manifest():
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    return importlib.import_module("manifest")


def _writeback(state_dir, summary, run_id, at, expected_identity=None):
    manifest = _suite_manifest()
    manifest.write_postdeploy_result(state_dir, summary, run_id=run_id, mode="read-only", at=at,
                                     expected_identity=expected_identity)
    return str(manifest.manifest_path(state_dir))


def _bind_identity(state_dir, plan, env=None):
    manifest = _suite_manifest()
    project = (plan or {}).get("project")
    env_project = str((env or {}).get("PROJECT") or "").strip()
    if env_project:
        project = env_project
    return manifest.bind_postdeploy_identity(state_dir, project=project)


def _attach_production_snapshot(plan, environ=None):
    if plan.get("snapshot") is not None:
        return plan
    try:
        values = load_effective_values(environ=environ)
    except TestConfigError:
        return plan
    return _attach_snapshot(plan, values, environ)


def post_deploy(plan, *, skip_flag=False, env=None, transport=None, state_dir=None, run_id=None,
                writer=None, at=None, bus=None, environ=None):
    """Run the read-only matrix after deploy. Failure does not touch containers or volumes."""
    plan = dict(plan)
    env = os.environ if env is None else env
    run_id = run_id or plan.get("run_id") or new_run_id()
    published = []
    owned_bus = None
    if bus is None and writer is None:
        owned_bus = open_event_bus(run_id=run_id)
        bus = owned_bus

    def publish(item):
        published.append(item.case)
        if writer is not None:
            writer(item)
        if bus is not None:
            _publish_result(bus, item)

    def finish_bus():
        if owned_bus is not None:
            owned_bus.close()

    expected_identity = None
    try:
        if state_dir is not None:
            try:
                expected_identity = _bind_identity(state_dir, plan, env)
            except Exception as exc:
                result = {
                    "status": "fail",
                    "runs": 0,
                    "run_id": run_id,
                    "writeback": getattr(exc, "code", "MANIFEST_IDENTITY"),
                    "detail": str(exc) or exc.__class__.__name__,
                    "summary": {
                        "mode": "read-only",
                        "status": "fail",
                        "counts": {"pass": 0, "fail": 1, "skipped": 0},
                        "cases": [],
                        "skipped": [],
                    },
                    "events": 1,
                }
                if bus is not None:
                    bus.emit(phase="post-deploy", event="test.summary", status="fail", message=result["writeback"])
                return result

        if post_test_disabled(skip_flag, env):
            summary = {
                "mode": "read-only",
                "status": "skipped",
                "counts": {"pass": 0, "fail": 0, "skipped": 1},
                "skipped": [{"case": "post-deploy", "reason": "post-test-disabled"}],
            }
            result = {"status": "off", "runs": 0, "reason": "post-test-disabled", "run_id": run_id, "summary": summary}
            if writer is not None:
                writer(summary)
            if bus is not None:
                bus.emit(phase="post-deploy", event="test.summary", status="skipped", message="post-test-disabled")
            if state_dir is not None:
                try:
                    result["manifest"] = _writeback(state_dir, summary, run_id, at, expected_identity)
                except Exception as exc:
                    result["status"] = "fail"
                    result["writeback"] = getattr(exc, "code", "MANIFEST_WRITEBACK")
                    result["detail"] = str(exc) or exc.__class__.__name__
            result["events"] = len(published) + 1
            return result

        _attach_production_snapshot(plan, environ if environ is not None else env)
        summary = run_mode(plan, "read-only", transport=transport, on_result=publish)
        if writer is not None:
            writer(summary)
        if bus is not None:
            bus.emit(
                phase="post-deploy",
                event="test.summary",
                status=summary["status"],
                message="read-only",
                counts=summary["counts"],
            )
        result = {
            "status": summary["status"],
            "runs": 1,
            "run_id": run_id,
            "summary": summary,
            "events": len(published) + 1,
        }
        if state_dir is not None:
            try:
                result["manifest"] = _writeback(state_dir, summary, run_id, at, expected_identity)
            except Exception as exc:
                result["status"] = "fail"
                result["writeback"] = getattr(exc, "code", "MANIFEST_WRITEBACK")
                result["detail"] = str(exc) or exc.__class__.__name__
        return result
    finally:
        finish_bus()


def post_deploy_exit(result):
    return 1 if result.get("status") == "fail" else 0


def post_deploy_cli(args, plan, out, transport_factory=None, environ=None):
    transport = None
    env = os.environ if environ is None else environ
    disabled = post_test_disabled(args.skip_post_test, env)
    if transport_factory and not disabled:
        transport = transport_factory(plan)
    state_dir = args.state_dir or env.get("MEGA2_AUTHORITY_ROOT") or env.get("AUTHORITY_ROOT")
    if not state_dir:
        deploy_dir = env.get("MEGA2_DEPLOY_DIR")
        project = plan.get("project") or env.get("PROJECT") or "mega2"
        if deploy_dir:
            state_dir = str(Path(deploy_dir) / "secrets" / str(project))
    bus = open_event_bus(
        events_path=args.events,
        stdout=sys.stderr if args.json else out,
        run_id=args.run_id or plan.get("run_id"),
    )
    try:
        result = post_deploy(
            plan,
            skip_flag=args.skip_post_test,
            env=env,
            transport=transport,
            state_dir=args.state_dir,
            run_id=args.run_id or plan.get("run_id"),
            bus=bus,
            environ=env,
        )
    finally:
        bus.close()
    if args.json:
        out.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    else:
        out.write("post-deploy test: " + result["status"] + "\n")
        out.write("# ignored " + str((result.get("summary") or {}).get("ignored", 0)) + " foreign row(s)\n")
    return post_deploy_exit(result)


if __name__ == "__main__":
    sys.exit(main())
