"""Post-deploy test runner for deploy-local.sh.

`read-only` is the default mode. The matrix is derived from the effective
deploy-local configuration (`config_loader` / `deploy-state.json`) unless the
caller supplies an explicit test document. A non-tty stdin is never read
implicitly.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path

MODES = ("read-only",)
SUITES = {"read-only": "test_readonly"}
DEFAULT_MODE = "read-only"
NDJSON_VERSION = 1
NDJSON_STREAM = "deploy-local-test"
TEST_SCOPE_PREFIX = "dltest-"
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
        state = config_loader.load_state(
            saved_path=saved,
            environ=environ,
            config_path=config_path,
            require_external_secrets=False,
        )
    except Exception as exc:
        raise TestConfigError("INVALID_INPUT", "effective configuration is invalid: " + str(exc)) from exc
    values = dict(state.get("values") or {})
    provenance = state.get("provenance") or {}
    if provenance.get("ports.mega2_http") not in (None, "default"):
        values["_port_explicit"] = True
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
    counts = {"pass": 0, "fail": 0, "skipped": 0}
    for item in results:
        if item.status == "pass":
            counts["pass"] += 1
        elif item.status == "fail":
            counts["fail"] += 1
        else:
            counts["skipped"] += 1
    return {
        "mode": mode,
        "status": "fail" if counts["fail"] else "pass",
        "counts": counts,
        "cases": [item.as_dict() for item in results],
        "skipped": [{"case": item.case, "reason": item.reason} for item in results if item.status == "skip"],
    }


def run_mode(plan, mode, *, dry_run=False, transport=None, stream=None):
    if mode not in MODES:
        raise TestConfigError("INVALID_MODE", "unsupported test mode: " + str(mode))
    plan.pop("_git_advertisement", None)
    plan.pop("_git_snapshot_pair", None)
    if dry_run:
        return matrix(plan, mode)
    suite = _suite(SUITES[mode])
    baseline = None
    bracket_error = None
    if hasattr(suite, "before_run"):
        try:
            baseline = suite.before_run(plan, transport)
        except Exception as exc:  # noqa: BLE001
            bracket_error = str(exc) or exc.__class__.__name__
    results = []
    ignored = 0
    if bracket_error:
        # A missing or incomplete baseline is a refusal: no probe may run.
        results.append(CaseResult("suite.reconcile", "scope.rows", "core", "fail", detail=bracket_error))
        summary = summarize(results, mode)
        summary["ignored"] = 0
        if stream is not None:
            for item in results:
                stream.write(item.line() + "\n")
            stream.write("# ignored 0 foreign row(s)\n")
        return summary
    for entry in suite_cases(plan, mode):
        if entry.skip_reason:
            results.append(CaseResult(entry.case, entry.group, entry.module, "skip", entry.skip_reason))
            continue
        try:
            outcome = entry.run(plan, transport)
        except Exception as exc:  # noqa: BLE001
            detail = str(exc) or exc.__class__.__name__
            ignored = max(ignored, int(getattr(exc, "ignored", 0) or 0))
            results.append(CaseResult(entry.case, entry.group, entry.module, "fail", detail=detail))
        else:
            if isinstance(outcome, dict) and "ignored" in outcome:
                ignored = max(ignored, int(outcome.get("ignored") or 0))
            results.append(CaseResult(entry.case, entry.group, entry.module, "pass"))
    if baseline is not None and hasattr(suite, "after_run"):
        try:
            finished = suite.after_run(plan, transport, baseline)
            if isinstance(finished, dict) and "ignored" in finished:
                ignored = max(ignored, int(finished.get("ignored") or 0))
            results.append(CaseResult("suite.reconcile", "scope.rows", "core", "pass"))
        except Exception as exc:  # noqa: BLE001
            detail = str(exc) or exc.__class__.__name__
            ignored = max(ignored, int(getattr(exc, "ignored", 0) or 0))
            results.append(CaseResult("suite.reconcile", "scope.rows", "core", "fail", detail=detail))
    elif bracket_error:
        results.append(CaseResult("suite.reconcile", "scope.rows", "core", "fail", detail=bracket_error))
    summary = summarize(results, mode)
    summary["ignored"] = ignored
    if stream is not None:
        for item in results:
            stream.write(item.line() + "\n")
        stream.write("# ignored " + str(ignored) + " foreign row(s)\n")
    return summary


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
    return parser.parse_args(argv)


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
    try:
        plan = resolve_plan(args, stdin, environ)
        transport = transport_factory(plan) if transport_factory and not args.dry_run else None
        summary = run_mode(plan, args.mode, dry_run=args.dry_run, transport=transport,
                           stream=None if args.json else out)
    except TestConfigError as exc:
        out.write(json.dumps({"error": {"code": exc.code, "message": exc.message}}) + "\n")
        return 2
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        out.write(json.dumps({"error": {"code": "INVALID_INPUT", "message": str(exc)}}) + "\n")
        return 2
    if args.json:
        out.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    elif args.dry_run:
        out.write(format_dry_run(summary))
    return 1 if summary.get("counts", {}).get("fail") else 0


def format_dry_run(summary):
    """Human preview. Plain --dry-run must not be silent."""
    lines = ["mode=" + str(summary.get("mode") or DEFAULT_MODE)]
    for row in summary.get("cases") or []:
        if row.get("decision") == "SKIP":
            lines.append("SKIP(" + str(row.get("reason") or "module-disabled") + ") " + row["case"])
        else:
            lines.append("run " + row["case"])
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.exit(main())
