"""DL-06 project scope, labels, ownership markers, preflight order, and Orb DNS probe."""

from __future__ import annotations

import contextlib
import hashlib
import http.server
import io
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import compose_gen
from deploy_local.py import manifest
from deploy_local.py import options_schema


STAGE = Path(__file__).resolve().parents[2]
SCRIPT = STAGE / "deploy-local.sh"
ROOT_COMPOSE_NAMES = compose_gen.ROOT_COMPOSE_NAMES
DEFAULT_PROBE_IMAGE = compose_gen.DEFAULT_PROBE_IMAGE


def _env(**updates):
    env = os.environ.copy()
    for key in (
        "MEGA2_DEPLOY_DIR",
        "MEGA2_DATA_DIR",
        "MEGA2_POSTGRES_DIR",
        "MEGA2_REDIS_DIR",
        "MEGA2_RUSTFS_DIR",
        "MEGA2_MEGA2_DATA_DIR",
        "DL_PROJECT",
        "DL_CONFIGURED_PROJECT",
        "DL_DEPLOY_DIR_CLI",
        "DL_CONFIGURED_DIR",
        "DL45_DRY_RUN",
        "COMPOSE_PROJECT_NAME",
    ):
        env.pop(key, None)
    for key, val in updates.items():
        if val is None:
            env.pop(key, None)
        else:
            env[key] = val
    return env


def _bash():
    if os.path.exists("/bin/bash"):
        return "/bin/bash"
    return "bash"


def _write_saved_state(deploy_dir: Path, project_name: str, home_dir: str | None = None):
    state = options_schema.initial_state(environ={"HOME": home_dir or str(deploy_dir.parent)})
    options_schema.apply_value(state, "deployment.project_name", project_name, "tui", environ={})
    options_schema.save_state(state, deploy_dir / "deploy-state.json")


def _write_recording_docker(
    bin_dir: Path,
    compose_out_json: Path,
    *,
    ps_ids: str = "",
    ps_services: dict | None = None,
    probe_rc: int = 0,
    require_no_compose_project_env: bool = False,
    inject_final_labels: dict | None = None,
    retained_volumes: list[str] | None = None,
) -> Path:
    log_path = bin_dir / "docker-calls.log"
    log_path.unlink(missing_ok=True)
    stub = bin_dir / "docker"
    svc_map_json = json.dumps(ps_services or {})
    inject_final_json = json.dumps(inject_final_labels or {})
    retained_vols_json = json.dumps(retained_volumes or [])
    script = f"""#!/usr/bin/env python3
import json, os, sys

log_file = {str(log_path)!r}
compose_json_file = {str(compose_out_json)!r}
ps_ids = {ps_ids!r}
ps_services = json.loads({svc_map_json!r})
probe_rc = {probe_rc}
require_no_env = {require_no_compose_project_env!r}
inject_final = json.loads({inject_final_json!r})
retained_vols = set(json.loads({retained_vols_json!r}))

args = sys.argv[1:]
with open(log_file, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if args[:1] == ["compose"]:
    if require_no_env and "COMPOSE_PROJECT_NAME" in os.environ:
        sys.stderr.write("COMPOSE_PROJECT_NAME leaked into docker compose environment\\n")
        sys.exit(9)
    if "config" in args and "--format" in args and "json" in args:
        doc = json.loads(open(compose_json_file, encoding="utf-8").read())
        f_files = []
        i = 0
        while i < len(args):
            if args[i] == "-f" and i + 1 < len(args):
                f_files.append(args[i + 1])
                i += 2
            else:
                i += 1
        for path in f_files[1:]:
            try:
                lines = open(path, encoding="utf-8").read().splitlines()
            except OSError:
                continue
            section = None
            item = None
            in_labels = False
            for line in lines:
                if line.startswith("#") or not line.strip():
                    continue
                if not line.startswith(" "):
                    section = line.rstrip(":").strip()
                    item = None
                    in_labels = False
                elif line.startswith("  ") and not line.startswith("    ") and line.strip().endswith(":"):
                    item = line.strip()[:-1]
                    in_labels = False
                elif line.startswith("    labels:"):
                    in_labels = True
                elif line.startswith("    ") and not line.startswith("      "):
                    in_labels = False
                elif in_labels and section and item and ":" in line:
                    k_raw, v_raw = line.strip().split(":", 1)
                    k = json.loads(k_raw.strip()) if k_raw.strip().startswith('"') else k_raw.strip()
                    v = json.loads(v_raw.strip()) if v_raw.strip().startswith('"') else v_raw.strip().strip("'")
                    bucket = doc.setdefault(section, {{}}).setdefault(item, {{}})
                    bucket.setdefault("labels", {{}})[k] = v
            raw_txt = open(path, encoding="utf-8").read()
            if "MEGA2_SAVED_BIND:" in raw_txt:
                for raw_ln in raw_txt.splitlines():
                    if raw_ln.strip().startswith("MEGA2_SAVED_BIND:"):
                        bp = raw_ln.split(":", 1)[1].strip().strip('"')
                        doc.setdefault("services", {{}}).setdefault("postgres", {{}}).setdefault("volumes", []).append(
                            {{"type": "bind", "source": bp, "target": "/var/lib/postgresql"}}
                        )
        if inject_final and any(os.path.basename(p) == "dl06-labels.yml" for p in f_files):
            for svc_name, extra in inject_final.items():
                svc_bucket = doc.setdefault("services", {{}}).setdefault(svc_name, {{}})
                svc_bucket.setdefault("labels", {{}}).update(extra)
        sys.stdout.write(json.dumps(doc))
        sys.exit(0)
    sys.exit(0)

if args[:2] == ["ps", "-aq"]:
    proj_val = ""
    svc_val = ""
    for i, a in enumerate(args):
        if a == "--filter" and i + 1 < len(args):
            flt = args[i + 1]
            if flt.startswith("label=com.docker.compose.project="):
                proj_val = flt.rsplit("=", 1)[1]
            elif flt.startswith("label=com.docker.compose.service="):
                svc_val = flt.rsplit("=", 1)[1]
    if svc_val:
        sys.stdout.write(ps_services.get(proj_val, {{}}).get(svc_val, ""))
    else:
        rows = json.loads(ps_ids) if ps_ids.startswith(chr(123)) else {{}}
        if isinstance(rows, dict):
            sys.stdout.write(rows.get(proj_val, ""))
        elif proj_val == ps_ids:
            sys.stdout.write("cid-123\\n")
    sys.exit(0)

if args[:1] == ["volume"]:
    if len(args) >= 3 and args[1] == "inspect" and args[2] in retained_vols:
        sys.exit(0)
    sys.exit(1 if "inspect" in args else 0)

if args[:1] == ["run"] and "nslookup" in " ".join(args):
    if probe_rc != 0:
        sys.stderr.write("stub orb dns probe failed\\n")
    sys.exit(probe_rc)

sys.exit(0)
"""
    stub.write_text(script, encoding="utf-8")
    stub.chmod(0o755)
    return log_path


# These shell fixtures use a recording Docker CLI and no live deployment.
# Check the post-deploy adapter's project and event destinations at its
# process boundary, alongside the existing engine and resource doubles.
_SCOPE_RUNTIME = (
    'make_tmp; dl_ensure_modules; tui_init; '
    'dl15_precheck_write() { return 0; }; '
    'dl15_run_guarded() { shift; "$@"; }; '
    'dl15_authority_override_path() { return 1; }; '
    'dl_test() { [[ "$#" == 5 && "$1" == --post-deploy && "$2" == --state-dir '
    '&& "$3" == "$AUTHORITY_ROOT" && "$4" == --events '
    '&& "$5" == "$AUTHORITY_ROOT/.post-deploy-events.ndjson" '
    '&& -f "$AUTHORITY_ROOT/scope-labels.yml" '
    '&& ( -z "$VOL_DIR_POSTGRES$VOL_DIR_REDIS$VOL_DIR_RUSTFS$VOL_DIR_MEGA2" '
    '|| -f "$AUTHORITY_ROOT/.mega2-scope.json" ) ]]; }; '
)


class ScopeTests(unittest.TestCase):
    def test_dl06_opens_secrets_only_after_project_resolution(self):
        opened = []

        def opener(path):
            opened.append(path)
            return path

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            tmp_work = troot / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            cli = os.path.join(tmp, "cli-dir")
            env_dir = os.path.join(tmp, "env-dir")
            cfg = os.path.join(tmp, "cfg-dir")
            home = os.path.join(tmp, "home")

            resolved = compose_gen.resolve_scope(
                cli_project="custom",
                configured_project="other",
                cli_dir=cli,
                environ={"MEGA2_DEPLOY_DIR": env_dir},
                configured_dir=cfg,
                home=home,
                compose_yaml_name="mega2-linux",
            )
            self.assertEqual(resolved["project"], "custom")
            self.assertEqual(resolved["project_source"], "cli")
            self.assertEqual(resolved["source"], "cli")
            self.assertTrue(resolved["authority_root"].endswith("/secrets/custom"))
            self.assertNotIn("mega2-linux", resolved["authority_root"])
            seen = compose_gen.open_resolved_scope(resolved, opener)
            self.assertEqual(opened, [resolved["authority_root"]])
            self.assertEqual(seen, resolved["authority_root"])
            self.assertFalse(os.path.exists(cli))

            # Saved deploy-state.json project_name agrees with --print-config AND dl06_resolve_scope.
            saved_dep = troot / "saved-state"
            saved_dep.mkdir(mode=0o700)
            _write_saved_state(saved_dep, "science", home)
            pc_proc = subprocess.run(
                [str(SCRIPT), "--print-config"],
                env=_env(MEGA2_DEPLOY_DIR=str(saved_dep), HOME=home, TMPDIR=str(tmp_work)),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(pc_proc.returncode, 0, pc_proc.stderr)
            pc_doc = json.loads(pc_proc.stdout)
            self.assertEqual(pc_doc["values"]["deployment.project_name"], "science")

            resolved_saved = compose_gen.resolve_scope(
                environ={"MEGA2_DEPLOY_DIR": str(saved_dep)},
                home=home,
                compose_yaml_name="mega2-linux",
            )
            self.assertEqual(resolved_saved["project"], "science")
            self.assertEqual(resolved_saved["project_source"], "saved")
            self.assertEqual(
                resolved_saved["authority_root"],
                os.path.join(str(saved_dep), "secrets", "science"),
            )

            # Trailing-space directory vs non-space sibling preserves exact spelling between --print-config and resolver.
            dir_space = troot / "space "
            dir_plain = troot / "space"
            dir_space.mkdir(mode=0o700)
            dir_plain.mkdir(mode=0o700)
            _write_saved_state(dir_space, "teamspace", home)
            _write_saved_state(dir_plain, "other", home)
            pc_space = subprocess.run(
                [str(SCRIPT), "--print-config"],
                env=_env(MEGA2_DEPLOY_DIR=str(dir_space), HOME=home, TMPDIR=str(tmp_work)),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(pc_space.returncode, 0, pc_space.stderr)
            self.assertEqual(json.loads(pc_space.stdout)["values"]["deployment.project_name"], "teamspace")
            wiz_space = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                    'resolve_state_dir; printf "PROJECT=%s\\nDEPLOY_DIR=%s\\nAUTHORITY=%s\\n" "$PROJECT" "$DEPLOY_DIR" "$AUTHORITY_ROOT"',
                    "bash",
                    str(SCRIPT),
                ],
                env=_env(MEGA2_DEPLOY_DIR=str(dir_space), HOME=home, TMPDIR=str(tmp_work)),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(wiz_space.returncode, 0, wiz_space.stderr)
            self.assertIn("PROJECT=teamspace\n", wiz_space.stdout)
            self.assertIn(f"AUTHORITY={dir_space}/secrets/teamspace\n", wiz_space.stdout)

            # Symlinked HOME / MEGA2_DEPLOY_DIR: absent deploy-state.json works identically in preview & wizard,
            # whereas saved deploy-state.json under a symlinked deploy root fails UNSAFE_PATH/2 in BOTH callers.
            real_home = troot / "real-home"
            real_home.mkdir(mode=0o700)
            sym_home = troot / "sym-home"
            sym_home.symlink_to(real_home)
            real_sym_dep = troot / "real-sym-dep"
            real_sym_dep.mkdir(mode=0o700)
            sym_dep = troot / "sym-dep"
            sym_dep.symlink_to(real_sym_dep)
            for dep_env in ({"HOME": str(sym_home)}, {"HOME": home, "MEGA2_DEPLOY_DIR": str(sym_dep)}):
                sym_pc = subprocess.run(
                    [str(SCRIPT), "--print-config"],
                    env=_env(TMPDIR=str(tmp_work), **dep_env),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(sym_pc.returncode, 0, sym_pc.stderr)
                sym_wiz = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                        'resolve_state_dir; printf "PROJECT=%s\\nDEPLOY_DIR=%s\\n" "$PROJECT" "$DEPLOY_DIR"',
                        "bash",
                        str(SCRIPT),
                    ],
                    env=_env(TMPDIR=str(tmp_work), **dep_env),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(sym_wiz.returncode, 0, sym_wiz.stderr)
                self.assertIn("PROJECT=mega2\n", sym_wiz.stdout)

            _write_saved_state(real_sym_dep, "teamsym", home)
            sym_saved_pc = subprocess.run(
                [str(SCRIPT), "--print-config"],
                env=_env(HOME=home, MEGA2_DEPLOY_DIR=str(sym_dep), TMPDIR=str(tmp_work)),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(sym_saved_pc.returncode, 2, sym_saved_pc.stdout)
            self.assertEqual(json.loads(sym_saved_pc.stderr)["error"]["code"], "UNSAFE_PATH")
            sym_saved_wiz = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                    'resolve_state_dir',
                    "bash",
                    str(SCRIPT),
                ],
                env=_env(HOME=home, MEGA2_DEPLOY_DIR=str(sym_dep), TMPDIR=str(tmp_work)),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(sym_saved_wiz.returncode, 2, sym_saved_wiz.stderr)
            self.assertIn("UNSAFE_PATH", sym_saved_wiz.stderr)

            # Rejection checks: /var/.., dotted team.alpha, uppercase, empty, missing HOME; resolve_state_dir preserves rc=2.
            for bad_kwargs in (
                {"cli_project": "Nope", "cli_dir": cli, "home": home},
                {"cli_project": "team.alpha", "cli_dir": cli, "home": home},
                {"cli_dir": "/", "home": home},
                {"cli_dir": "/var/..", "home": home},
                {"cli_dir": "", "home": ""},
                {"cli_dir": "~/mega", "home": ""},
            ):
                with self.assertRaises(options_schema.ConfigError):
                    compose_gen.resolve_scope(**bad_kwargs)
            self.assertEqual(opened, [resolved["authority_root"]])
            self.assertFalse(os.path.exists(cli))

            for bad_env in (
                _env(HOME=home, DL_PROJECT="Nope", DL_DEPLOY_DIR_CLI=cli, TMPDIR=str(tmp_work)),
                _env(HOME=home, DL_PROJECT="team.alpha", DL_DEPLOY_DIR_CLI=cli, TMPDIR=str(tmp_work)),
                _env(HOME=home, DL_DEPLOY_DIR_CLI="/", TMPDIR=str(tmp_work)),
                _env(HOME=home, DL_DEPLOY_DIR_CLI="/var/..", TMPDIR=str(tmp_work)),
                _env(HOME=None, DL_DEPLOY_DIR_CLI="~/mega", TMPDIR=str(tmp_work)),
                _env(HOME=None, TMPDIR=str(tmp_work)),
            ):
                bad_proc = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; resolve_state_dir',
                        "bash",
                        str(SCRIPT),
                    ],
                    env=bad_env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(bad_proc.returncode, 2, (bad_env, bad_proc.stdout, bad_proc.stderr))
                self.assertFalse(os.path.exists(os.path.join(cli, "secrets")))

            # Relative path and "." parity between Python and Bash.
            rel_cwd = os.path.realpath(os.path.join(tmp, "work"))
            os.makedirs(rel_cwd)
            py_rel = compose_gen.resolve_scope(cli_dir="rel dir", cwd=rel_cwd, home=home)
            sh_rel = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; dl06_resolve_scope; printf "%s\\n" "$AUTHORITY_ROOT"',
                    "bash",
                    str(SCRIPT),
                ],
                cwd=rel_cwd,
                env=_env(HOME=home, DL_DEPLOY_DIR_CLI="rel dir", TMPDIR=str(tmp_work)),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(sh_rel.returncode, 0, sh_rel.stderr)
            self.assertEqual(sh_rel.stdout.strip(), py_rel["authority_root"])

    def test_dl06_legacy_default_upgrade_mode_isolation_and_explicit_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            storage_json = root / "storage-base.json"
            storage_json.write_text(
                json.dumps(
                    {
                        "name": "mega2-linux",
                        "services": {
                            "postgres": {"image": "postgres:18.7-alpine3.24"},
                            "redis": {"image": "redis:8.10.1-alpine3.23"},
                            "rustfs": {"image": "rustfs/rustfs:1.0.7"},
                            "rustfs-init": {"image": "rustfs/rc:v0.1.38"},
                            "mega2": {"image": "genedna/mega2:latest"},
                        },
                        "networks": {"default": {}},
                        "volumes": {
                            "mega2-postgres": {},
                            "mega2-redis": {},
                            "mega2-rustfs": {},
                            "mega2-data": {},
                        },
                    }
                ),
                encoding="utf-8",
            )
            megaui_json = root / "megaui-base.json"
            megaui_json.write_text(
                json.dumps(
                    {
                        "name": "mega2-megaui-linux",
                        "services": {
                            "postgres": {"image": "postgres:18.7-alpine3.24"},
                            "redis": {"image": "redis:8.10.1-alpine3.23"},
                            "rustfs": {"image": "rustfs/rustfs:1.0.7"},
                            "rustfs-init": {"image": "rustfs/rc:v0.1.38"},
                            "mega2": {"image": "genedna/mega2:latest"},
                            "website-db-init": {"image": "genedna/megaui-db-init:latest"},
                            "megaui-collab": {"image": "genedna/megaui-collab:latest"},
                            "megaui-next": {"image": "genedna/megaui:latest"},
                        },
                        "networks": {"default": {}},
                        "volumes": {
                            "mega2-postgres": {},
                            "mega2-redis": {},
                            "mega2-rustfs": {},
                            "mega2-data": {},
                        },
                    }
                ),
                encoding="utf-8",
            )
            storage_yml = root / "linux-storage-only-compose.yml"
            storage_yml.write_text(
                "name: mega2-linux\nservices:\n  mega2:\n    network_mode: host\n    environment:\n      MEGA_CEDAR__ENFORCEMENT: \"off\"\n",
                encoding="utf-8",
            )
            megaui_yml = root / "linux-megaui-compose.yml"
            megaui_yml.write_text(
                "name: mega2-megaui-linux\nservices:\n  megaui-next:\n    network_mode: host\n  mega2:\n    network_mode: host\n    environment:\n      MEGA_CEDAR__ENFORCEMENT: \"off\"\n",
                encoding="utf-8",
            )

            # 1. Existing legacy megaui + adding storage-only + rerunning megaui keeps BOTH unlocked!
            st_mix = root / "state-mix"
            leg_mui_sec = st_mix / "secrets" / "mega2-megaui-linux"
            leg_mui_sec.mkdir(parents=True, mode=0o700)
            (leg_mui_sec / "deploy-local.compose.yml").write_text(
                "services:\n  megaui-next:\n    ports: ['3000:3000']\n",
                encoding="utf-8",
            )
            uni_sto_sec = st_mix / "secrets" / "mega2"
            uni_sto_sec.mkdir(parents=True, mode=0o700)
            (uni_sto_sec / "scope-labels.yml").write_text(
                "services:\n  mega2:\n    labels:\n      com.mega2.project: mega2\n",
                encoding="utf-8",
            )
            _write_recording_docker(
                fake_bin,
                megaui_json,
                ps_ids=json.dumps({"mega2-megaui-linux": "cid-mui\n", "mega2": "cid-sto\n"}),
                ps_services={
                    "mega2-megaui-linux": {"megaui-next": "cid-mui\n", "mega2": "cid-m2\n"},
                    "mega2": {"mega2": "cid-sto\n"},
                },
                require_no_compose_project_env=True,
            )
            rerun_mui = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'HOST_OS=linux; dl06_resolve_scope; prepare_deployment "$2"; printf "PROJECT=%s\\nSOURCE=%s\\nRECREATE=%s\\nMODE=%s\\n" "$PROJECT" "$DL06_PROJECT_SOURCE" "$RECREATE" "$MODE"',
                    "bash",
                    str(SCRIPT),
                    str(megaui_yml),
                ],
                env=_env(
                    HOME=str(root / "home"),
                    MEGA2_DEPLOY_DIR=str(st_mix),
                    COMPOSE_PROJECT_NAME="ambient-override-ignored",
                    PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(rerun_mui.returncode, 0, rerun_mui.stderr)
            self.assertIn("PROJECT=mega2-megaui-linux\n", rerun_mui.stdout)
            self.assertIn("SOURCE=legacy-default\n", rerun_mui.stdout)
            self.assertIn("RECREATE=1\n", rerun_mui.stdout)

            # 2. New MegaUI install at unified `mega2` (with saved override) followed by storage-only isolates storage-only!
            st_new_mui = root / "state-new-mui"
            uni_mui_sec = st_new_mui / "secrets" / "mega2"
            uni_mui_sec.mkdir(parents=True, mode=0o700)
            (uni_mui_sec / "deploy-local.compose.yml").write_text(
                "services:\n  megaui-next:\n    ports: ['3001:3000']\n",
                encoding="utf-8",
            )
            _write_recording_docker(
                fake_bin,
                storage_json,
                ps_ids=json.dumps({"mega2": "cid-new-mui\n"}),
                ps_services={"mega2": {"megaui-next": "cid-new-mui\n", "mega2": "cid-m2\n"}},
                require_no_compose_project_env=True,
            )
            add_sto = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'HOST_OS=linux; dl06_resolve_scope; prepare_deployment "$2"; printf "PROJECT=%s\\nSOURCE=%s\\nGATEWAY=%s\\nRECREATE=%s\\n" "$PROJECT" "$DL06_PROJECT_SOURCE" "$GATEWAY_DIR" "$RECREATE"',
                    "bash",
                    str(SCRIPT),
                    str(storage_yml),
                ],
                env=_env(
                    HOME=str(root / "home"),
                    MEGA2_DEPLOY_DIR=str(st_new_mui),
                    PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(add_sto.returncode, 0, add_sto.stderr)
            self.assertIn("PROJECT=mega2-linux\n", add_sto.stdout)
            self.assertIn("SOURCE=mode-isolated\n", add_sto.stdout)
            self.assertIn(f"GATEWAY={st_new_mui}/secrets/mega2-linux\n", add_sto.stdout)
            self.assertIn("RECREATE=0\n", add_sto.stdout)

            # 3. Explicit project holding megaui refuses storage-only with STACK_MODE_MISMATCH (rc 2).
            _write_saved_state(st_new_mui, "mega2", str(root / "home"))
            mismatch = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'HOST_OS=linux; dl06_resolve_scope; prepare_deployment "$2"',
                    "bash",
                    str(SCRIPT),
                    str(storage_yml),
                ],
                env=_env(
                    HOME=str(root / "home"),
                    MEGA2_DEPLOY_DIR=str(st_new_mui),
                    PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(mismatch.returncode, 2, mismatch.stderr)
            self.assertIn("STACK_MODE_MISMATCH", mismatch.stderr)

            # 4. Explicit second project NEVER inherits legacy secrets/mega2-linux override or bind dirs.
            st_legacy = root / "state-legacy"
            leg_sec = st_legacy / "secrets" / "mega2-linux"
            leg_sec.mkdir(parents=True, mode=0o700)
            legacy_pg = root / "legacy-pg"
            legacy_pg.mkdir()
            (leg_sec / "deploy-local.compose.yml").write_text(
                f"services:\n  postgres:\n    environment:\n      MEGA2_SAVED_BIND: {legacy_pg}\n",
                encoding="utf-8",
            )
            _write_saved_state(st_legacy, "secondproj", str(root / "home"))
            _write_recording_docker(
                fake_bin,
                storage_json,
                ps_ids=json.dumps({"mega2-linux": "cid-old\n"}),
                ps_services={"mega2-linux": {"mega2": "cid-old\n"}},
            )
            isolated = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'HOST_OS=linux; dl06_resolve_scope; prepare_deployment "$2"; printf "PROJECT=%s\\nGATEWAY=%s\\nPG=%s\\nRECREATE=%s\\n" "$PROJECT" "$GATEWAY_DIR" "$VOL_DIR_POSTGRES" "$RECREATE"',
                    "bash",
                    str(SCRIPT),
                    str(storage_yml),
                ],
                env=_env(
                    HOME=str(root / "home"),
                    MEGA2_DEPLOY_DIR=str(st_legacy),
                    PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(isolated.returncode, 0, isolated.stderr)
            self.assertIn("PROJECT=secondproj\n", isolated.stdout)
            self.assertIn(f"GATEWAY={st_legacy}/secrets/secondproj\n", isolated.stdout)
            self.assertIn("PG=\n", isolated.stdout)
            self.assertIn("RECREATE=0\n", isolated.stdout)

            # 5. Same-mode ambiguity (both legacy mega2-linux and unified mega2 hold storage) fails closed rc=2.
            (st_legacy / "deploy-state.json").unlink()
            (st_legacy / "secrets" / "mega2").mkdir(parents=True, mode=0o700)
            (st_legacy / "secrets" / "mega2" / "scope-labels.yml").write_text(
                "services:\n  mega2:\n    labels:\n      com.mega2.project: mega2\n",
                encoding="utf-8",
            )
            _write_recording_docker(
                fake_bin,
                storage_json,
                ps_ids=json.dumps({"mega2-linux": "cid-old\n", "mega2": "cid-u\n"}),
                ps_services={"mega2-linux": {"mega2": "cid-old\n"}, "mega2": {"mega2": "cid-u\n"}},
            )
            ambiguous = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'HOST_OS=linux; dl06_resolve_scope; prepare_deployment "$2"',
                    "bash",
                    str(SCRIPT),
                    str(storage_yml),
                ],
                env=_env(
                    HOME=str(root / "home"),
                    MEGA2_DEPLOY_DIR=str(st_legacy),
                    PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(ambiguous.returncode, 2, ambiguous.stderr)
            self.assertIn("AMBIGUOUS_LEGACY_PROJECT", ambiguous.stderr)

            # 6. Fresh install with no legacy state resolves to unified PROJECT=mega2.
            _write_recording_docker(fake_bin, storage_json, ps_ids="")
            st_fresh = root / "state-fresh"
            fresh = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'HOST_OS=linux; dl06_resolve_scope; prepare_deployment "$2"; printf "PROJECT=%s\\nGATEWAY=%s\\n" "$PROJECT" "$GATEWAY_DIR"',
                    "bash",
                    str(SCRIPT),
                    str(storage_yml),
                ],
                env=_env(
                    HOME=str(root / "home"),
                    MEGA2_DEPLOY_DIR=str(st_fresh),
                    PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(fresh.returncode, 0, fresh.stderr)
            self.assertIn("PROJECT=mega2\n", fresh.stdout)
            self.assertIn(f"GATEWAY={st_fresh}/secrets/mega2\n", fresh.stdout)

            # 7. Deployment directory named after a megaui service (megaui-next-data) never misclassifies storage-only!
            st_svc_dir = root / "megaui-next-data"
            uni_s_sec = st_svc_dir / "secrets" / "mega2"
            uni_s_sec.mkdir(parents=True, mode=0o700)
            (uni_s_sec / "scope-labels.yml").write_text(
                "services:\n  mega2:\n    labels:\n      com.mega2.project: mega2\n"
                f"      com.mega2.authority_root: {json.dumps(str(uni_s_sec))}\n",
                encoding="utf-8",
            )
            _write_recording_docker(
                fake_bin,
                storage_json,
                ps_ids=json.dumps({"mega2": "cid-sto-name\n"}),
                ps_services={"mega2": {"mega2": "cid-sto-name\n"}},
            )
            repeat_sto = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'HOST_OS=linux; dl06_resolve_scope; prepare_deployment "$2"; printf "PROJECT=%s\\nSOURCE=%s\\n" "$PROJECT" "$DL06_PROJECT_SOURCE"',
                    "bash",
                    str(SCRIPT),
                    str(storage_yml),
                ],
                env=_env(
                    HOME=str(root / "home"),
                    MEGA2_DEPLOY_DIR=str(st_svc_dir),
                    PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(repeat_sto.returncode, 0, repeat_sto.stderr)
            self.assertIn("PROJECT=mega2\n", repeat_sto.stdout)
            self.assertIn("SOURCE=default\n", repeat_sto.stdout)

            # 8. Conflicting legacy project (secrets/mega2-linux holds megaui) is NEVER adopted for storage-only;
            #    when mega2 is free -> keeps mega2; when both hold megaui -> fails STACK_MODE_MISMATCH (rc 2).
            st_bad_leg = root / "state-conflicting-legacy"
            bad_leg_sec = st_bad_leg / "secrets" / "mega2-linux"
            bad_leg_sec.mkdir(parents=True, mode=0o700)
            (bad_leg_sec / "scope-labels.yml").write_text(
                "services:\n  megaui-next:\n    labels:\n      com.mega2.project: mega2-linux\n",
                encoding="utf-8",
            )
            _write_recording_docker(
                fake_bin,
                storage_json,
                ps_ids=json.dumps({"mega2-linux": "cid-leg-mui\n"}),
                ps_services={"mega2-linux": {"megaui-next": "cid-leg-mui\n"}},
            )
            leg_mui_free = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'HOST_OS=linux; dl06_resolve_scope; prepare_deployment "$2"; printf "PROJECT=%s\\n" "$PROJECT"',
                    "bash",
                    str(SCRIPT),
                    str(storage_yml),
                ],
                env=_env(
                    HOME=str(root / "home"),
                    MEGA2_DEPLOY_DIR=str(st_bad_leg),
                    PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(leg_mui_free.returncode, 0, leg_mui_free.stderr)
            self.assertIn("PROJECT=mega2\n", leg_mui_free.stdout)

            uni_also_mui = st_bad_leg / "secrets" / "mega2"
            uni_also_mui.mkdir(parents=True, mode=0o700)
            (uni_also_mui / "scope-labels.yml").write_text(
                "services:\n  megaui-next:\n    labels:\n      com.mega2.project: mega2\n",
                encoding="utf-8",
            )
            _write_recording_docker(
                fake_bin,
                storage_json,
                ps_ids=json.dumps({"mega2-linux": "cid-leg-mui\n", "mega2": "cid-uni-mui\n"}),
                ps_services={"mega2-linux": {"megaui-next": "cid-leg-mui\n"}, "mega2": {"megaui-next": "cid-uni-mui\n"}},
            )
            both_conflict = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'HOST_OS=linux; dl06_resolve_scope; prepare_deployment "$2"',
                    "bash",
                    str(SCRIPT),
                    str(storage_yml),
                ],
                env=_env(
                    HOME=str(root / "home"),
                    MEGA2_DEPLOY_DIR=str(st_bad_leg),
                    PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(both_conflict.returncode, 2, both_conflict.stderr)
            self.assertIn("STACK_MODE_MISMATCH", both_conflict.stderr)

            # 9. Orphaned unknown-mode state under mega2 fails closed rc=2 until deployment.project_name is set explicitly.
            st_unk = root / "state-unknown-uni"
            unk_ca = st_unk / "secrets" / "mega2" / "ca"
            unk_ca.mkdir(parents=True, mode=0o700)
            (unk_ca / "ca.crt").write_text("dummy-ca\n", encoding="utf-8")
            _write_recording_docker(fake_bin, storage_json, ps_ids=json.dumps({"mega2": "cid-unk\n"}))
            unk_fail = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'HOST_OS=linux; dl06_resolve_scope; prepare_deployment "$2"',
                    "bash",
                    str(SCRIPT),
                    str(storage_yml),
                ],
                env=_env(
                    HOME=str(root / "home"),
                    MEGA2_DEPLOY_DIR=str(st_unk),
                    PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(unk_fail.returncode, 2, unk_fail.stderr)
            self.assertIn("AMBIGUOUS_LEGACY_PROJECT", unk_fail.stderr)
            self.assertIn("deployment.project_name", unk_fail.stderr)

            _write_saved_state(st_unk, "mega2", str(root / "home"))
            unk_recovered = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'HOST_OS=linux; dl06_resolve_scope; prepare_deployment "$2"; printf "PROJECT=%s\\n" "$PROJECT"',
                    "bash",
                    str(SCRIPT),
                    str(storage_yml),
                ],
                env=_env(
                    HOME=str(root / "home"),
                    MEGA2_DEPLOY_DIR=str(st_unk),
                    PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(unk_recovered.returncode, 0, unk_recovered.stderr)
            self.assertIn("PROJECT=mega2\n", unk_recovered.stdout)

            # 10. Partial pre-DL-06 MegaUI override naming ONLY `mega2` after `docker compose down` (retained volumes,
            #     zero containers) OR partial container removal (only `mega2` container left running) must still
            #     adopt legacy MegaUI project + saved bind on BOTH Linux and macOS (while contradicting complete
            #     scope-labels.yml `storage` still refuses/isolates properly).
            mac_megaui_yml = root / "macos-orbstack-megaui-compose.yml"
            mac_megaui_yml.write_text(
                "name: mega2-megaui-macos\nservices:\n  megaui-next:\n    ports: ['3000:3000']\n  mega2:\n    environment:\n      MEGA2_ORB: mega2-rustfs.orb.local\n      MEGA_CEDAR__ENFORCEMENT: \"off\"\n",
                encoding="utf-8",
            )
            mac_megaui_json = json.loads(megaui_json.read_text(encoding="utf-8"))
            mac_megaui_json["name"] = "mega2-megaui-macos"
            mac_megaui_json_file = root / "mac-megaui-base.json"
            mac_megaui_json_file.write_text(json.dumps(mac_megaui_json), encoding="utf-8")
            for plat, tpl_yml, tpl_json, exp_leg in (
                ("linux", megaui_yml, megaui_json, "mega2-megaui-linux"),
                ("macos", mac_megaui_yml, mac_megaui_json_file, "mega2-megaui-macos"),
            ):
                part_pg = root / f"part-pg-{plat}"
                part_pg.mkdir()
                st_part = root / f"state-partial-{plat}"
                part_sec = st_part / "secrets" / exp_leg
                part_sec.mkdir(parents=True, mode=0o700)
                (part_sec / "deploy-local.compose.yml").write_text(
                    "services:\n  mega2:\n    environment:\n      MEGA_OCI__ENABLED: \"true\"\n"
                    f"      MEGA2_SAVED_BIND: {part_pg}\n",
                    encoding="utf-8",
                )
                # 10a: containers down, retained legacy volume.
                _write_recording_docker(
                    fake_bin,
                    tpl_json,
                    ps_ids="",
                    retained_volumes=[f"{exp_leg}_mega2-postgres"],
                )
                res_def = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                        'HOST_OS="$3"; dl06_resolve_scope; prepare_deployment "$2"; printf "PROJECT=%s\\nSOURCE=%s\\nVOLUME_ACTION=%s\\n" "$PROJECT" "$DL06_PROJECT_SOURCE" "$VOLUME_ACTION"',
                        "bash",
                        str(SCRIPT),
                        str(tpl_yml),
                        plat,
                    ],
                    env=_env(
                        HOME=str(root / "home"),
                        MEGA2_DEPLOY_DIR=str(st_part),
                        PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                        TMPDIR=str(tmp_work),
                    ),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(res_def.returncode, 0, res_def.stderr)
                self.assertIn(f"PROJECT={exp_leg}\n", res_def.stdout)
                self.assertIn("SOURCE=legacy-default\n", res_def.stdout)
                self.assertIn("VOLUME_ACTION=keep\n", res_def.stdout)

                # 10b: partial removal (ONLY shared mega2 container remains; UI containers removed) + retained volume.
                _write_recording_docker(
                    fake_bin,
                    tpl_json,
                    ps_ids=json.dumps({exp_leg: "cid-shared-mega2\n"}),
                    ps_services={exp_leg: {"mega2": "cid-shared-mega2\n"}},
                    retained_volumes=[f"{exp_leg}_mega2-postgres"],
                )
                res_part_rem = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                        'HOST_OS="$3"; dl06_resolve_scope; prepare_deployment "$2"; printf "PROJECT=%s\\nSOURCE=%s\\nVOLUME_ACTION=%s\\n" "$PROJECT" "$DL06_PROJECT_SOURCE" "$VOLUME_ACTION"',
                        "bash",
                        str(SCRIPT),
                        str(tpl_yml),
                        plat,
                    ],
                    env=_env(
                        HOME=str(root / "home"),
                        MEGA2_DEPLOY_DIR=str(st_part),
                        PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                        TMPDIR=str(tmp_work),
                    ),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(res_part_rem.returncode, 0, res_part_rem.stderr)
                self.assertIn(f"PROJECT={exp_leg}\n", res_part_rem.stdout)
                self.assertIn("SOURCE=legacy-default\n", res_part_rem.stdout)
                self.assertIn("VOLUME_ACTION=keep\n", res_part_rem.stdout)

                _write_saved_state(st_part, exp_leg, str(root / "home"))
                res_exp = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                        'HOST_OS="$3"; dl06_resolve_scope; prepare_deployment "$2"; printf "PROJECT=%s\\nVOLUME_ACTION=%s\\n" "$PROJECT" "$VOLUME_ACTION"',
                        "bash",
                        str(SCRIPT),
                        str(tpl_yml),
                        plat,
                    ],
                    env=_env(
                        HOME=str(root / "home"),
                        MEGA2_DEPLOY_DIR=str(st_part),
                        PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                        TMPDIR=str(tmp_work),
                    ),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(res_exp.returncode, 0, res_exp.stderr)
                self.assertIn(f"PROJECT={exp_leg}\n", res_exp.stdout)
                self.assertIn("VOLUME_ACTION=keep\n", res_exp.stdout)

            # 10c: authoritative complete scope-labels.yml saying `storage` under `mega2-megaui-linux` still catches explicit STACK_MODE_MISMATCH.
            _write_recording_docker(fake_bin, megaui_json, ps_ids="")
            (root / "state-partial-linux" / "secrets" / "mega2-megaui-linux" / "scope-labels.yml").write_text(
                "services:\n  mega2:\n    labels:\n      com.mega2.project: mega2-megaui-linux\n",
                encoding="utf-8",
            )
            res_contra = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'HOST_OS=linux; dl06_resolve_scope; prepare_deployment "$2"',
                    "bash",
                    str(SCRIPT),
                    str(megaui_yml),
                ],
                env=_env(
                    HOME=str(root / "home"),
                    MEGA2_DEPLOY_DIR=str(root / "state-partial-linux"),
                    PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res_contra.returncode, 2, res_contra.stderr)
            self.assertIn("STACK_MODE_MISMATCH", res_contra.stderr)

            # Exact legacy names only in dl06_project_stack_mode (team-megaui-nightly != *-megaui-* legacy).
            _write_recording_docker(
                fake_bin,
                storage_json,
                ps_ids=json.dumps({"team-megaui-nightly": "cid-team-sto\n"}),
                ps_services={"team-megaui-nightly": {"mega2": "cid-team-sto\n"}},
            )
            st_team_nonleg = root / "state-team-nonleg"
            (st_team_nonleg / "secrets" / "team-megaui-nightly").mkdir(parents=True, mode=0o700)
            stack_probe = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; '
                    'printf "team=%s|leg_lin=%s|leg_mac=%s|sto_lin=%s|sto_mac=%s\\n" '
                    '"$(dl06_project_stack_mode team-megaui-nightly)" '
                    '"$(dl06_project_stack_mode mega2-megaui-linux)" '
                    '"$(dl06_project_stack_mode mega2-megaui-macos)" '
                    '"$(dl06_project_stack_mode mega2-linux)" '
                    '"$(dl06_project_stack_mode mega2-macos)"; '
                    'STATE_DIR="$3"; DEPLOY_DIR="$3"; '
                    'printf "team_idle=%s\\n" "$(dl06_project_stack_mode team-megaui-absent)"',
                    "bash",
                    str(SCRIPT),
                    str(st_team_nonleg),
                    str(root / "state-team-empty"),
                ],
                env=_env(
                    HOME=str(root / "home"),
                    PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(stack_probe.returncode, 0, stack_probe.stderr)
            self.assertIn("team=storage|leg_lin=megaui|leg_mac=megaui|sto_lin=storage|sto_mac=storage", stack_probe.stdout)
            self.assertIn("team_idle=unknown", stack_probe.stdout)

    def test_dl06_scope_labels_escaping_and_final_verification(self):
        authority = "/var/mega2/dir-$HOME-$SAMPLE/secrets/team"
        canon_authority = compose_gen._canonical_physical_path(authority)
        canon_esc = canon_authority.replace("$", "$$")
        model = compose_gen.base_model("team", authority, "megaui")
        model["services"]["nginx"] = {
            "labels": {
                "com.mega2.deployment_id": "nope",
                "authority_schema": "1",
                "com.mega2.authority_schema": "1",
            }
        }
        compose_gen.stamp_labels(model, "team", authority)
        self.assertEqual(compose_gen.count_label_gaps(model), 0)
        text = compose_gen.emit_model(model)
        self.assertNotIn("authority_schema", text)
        self.assertNotIn("deployment_id", text)
        self.assertIn(canon_esc, text)

        with self.assertRaises(options_schema.ConfigError) as forbidden_in:
            compose_gen.model_from_compose_config(
                {
                    "services": {"mega2": {"labels": {"com.mega2.deployment_id": "old"}}},
                    "networks": {"default": {}},
                    "volumes": {"mega2-data": {}},
                },
                "team",
                authority,
            )
        self.assertEqual(forbidden_in.exception.code, "FORBIDDEN_PREMANIFEST_LABEL")

        good_rendered = {
            "services": {
                "mega2": {
                    "labels": {
                        "com.mega2.project": "team",
                        "com.mega2.authority_root": canon_esc,
                    }
                }
            },
            "networks": {
                "default": {
                    "labels": {
                        "com.mega2.project": "team",
                        "com.mega2.authority_root": canon_esc,
                    }
                }
            },
            "volumes": {
                "mega2-data": {
                    "labels": {
                        "com.mega2.project": "team",
                        "com.mega2.authority_root": canon_esc,
                    }
                }
            },
        }
        self.assertTrue(compose_gen.verify_rendered_config(good_rendered, "team", authority))

        with tempfile.TemporaryDirectory() as sym_tmp:
            sroot = Path(sym_tmp)
            real_dep = sroot / "real-dep"
            real_dep.mkdir(mode=0o700)
            sym_dep = sroot / "sym-dep"
            sym_dep.symlink_to(real_dep)
            sym_auth = sym_dep / "secrets" / "team"
            sym_labels = compose_gen.scope_labels("team", str(sym_auth))
            sym_scope = compose_gen.write_scope(
                str(sym_auth),
                "team",
                [{"role": "postgres", "host_path": str(sroot / "pg-sym")}],
            )
            scope_doc = json.loads(Path(sym_scope["scope_path"]).read_text(encoding="utf-8"))
            self.assertEqual(sym_labels["com.mega2.authority_root"], scope_doc["authority_root"])
            marker_doc = json.loads(Path(sym_scope["markers"][0]).read_text(encoding="utf-8"))
            self.assertEqual(sym_labels["com.mega2.authority_root"], marker_doc["authority_root"])

        expanded_bad = json.loads(json.dumps(good_rendered))
        expanded_bad["services"]["mega2"]["labels"]["com.mega2.authority_root"] = "/var/mega2/dir--/secrets/team"
        with self.assertRaises(options_schema.ConfigError) as gap_err:
            compose_gen.verify_rendered_config(expanded_bad, "team", authority)
        self.assertEqual(gap_err.exception.code, "LABEL_GAP")

        with tempfile.TemporaryDirectory() as tmp:
            bad_json = Path(tmp) / "final-bad.json"
            forbidden_rendered = json.loads(json.dumps(good_rendered))
            forbidden_rendered["services"]["mega2"]["labels"]["authority_schema"] = "1"
            bad_json.write_text(json.dumps(forbidden_rendered), encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(STAGE / "scripts" / "deploy_local" / "py" / "compose_gen.py"),
                    "verify-final",
                    str(bad_json),
                    "team",
                    authority,
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(json.loads(proc.stderr)["error"]["code"], "FORBIDDEN_PREMANIFEST_LABEL")

    def test_dl06_external_volumes_and_networks_skip_scope_labels(self):
        authority = "/var/mega2/secrets/team"
        nonce = "0" * 32
        cfg = {
            "services": {"mega2": {}, "nginx": {}},
            "networks": {
                "default": {},
                "ext-net": {"external": True, "name": "ext-net-1"},
            },
            "volumes": {
                "mega2-data": {},
                "mega2-config": {"external": True, "name": f"mega2-config-{nonce}"},
                "mega2-secrets": {"external": True, "name": f"mega2-secrets-{nonce}"},
            },
        }
        model = compose_gen.model_from_compose_config(cfg, "team", authority, platform="linux")
        self.assertEqual(set(model["networks"]), {"default"})
        self.assertEqual(set(model["volumes"]), {"mega2-data"})
        self.assertEqual(compose_gen.count_label_gaps(model), 0)

        rendered = json.loads(json.dumps(cfg))
        labels = compose_gen.scope_labels("team", authority)
        rendered["services"]["mega2"]["labels"] = dict(labels)
        rendered["services"]["nginx"]["labels"] = dict(labels)
        rendered["networks"]["default"]["labels"] = dict(labels)
        rendered["volumes"]["mega2-data"]["labels"] = dict(labels)
        compose_gen.verify_rendered_config(rendered, "team", authority, platform="linux")

        bad_ext = json.loads(json.dumps(rendered))
        bad_ext["volumes"]["mega2-config"]["labels"] = {"authority_schema": "1"}
        with self.assertRaises(options_schema.ConfigError) as err:
            compose_gen.verify_rendered_config(bad_ext, "team", authority, platform="linux")
        self.assertEqual(err.exception.code, "FORBIDDEN_PREMANIFEST_LABEL")

    def test_dl06_scope_file_mode_0600_and_unwritable_or_0333_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority = os.path.join(tmp, "secrets", "team")
            pg = os.path.join(tmp, "pgdata")
            result = compose_gen.write_scope(
                authority,
                "team",
                [{"role": "postgres", "host_path": pg}],
            )
            self.assertTrue(result["written"])
            self.assertEqual(stat.S_IMODE(os.stat(authority).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(result["scope_path"]).st_mode), 0o600)
            payload = json.loads(Path(result["scope_path"]).read_text(encoding="utf-8"))
            self.assertEqual(payload["authority_schema"], 0)
            self.assertIsInstance(payload["authority_schema"], int)
            self.assertEqual(payload["project"], "team")
            info = os.stat(payload["binds"][0]["realpath"])
            self.assertEqual(payload["binds"][0]["dev"], info.st_dev)
            self.assertEqual(payload["binds"][0]["ino"], info.st_ino)
            self.assertEqual(payload["binds"][0]["st_dev"], info.st_dev)
            self.assertEqual(payload["binds"][0]["st_ino"], info.st_ino)
            self.assertEqual(stat.S_IMODE(os.stat(result["markers"][0]).st_mode), 0o600)

            dry_root = os.path.join(tmp, "dry-authority")
            dry = compose_gen.write_scope(
                dry_root,
                "team",
                [{"role": "postgres", "host_path": os.path.join(tmp, "dry-pg")}],
                dry_run=True,
            )
            self.assertFalse(dry["written"])
            self.assertFalse(os.path.exists(dry_root))

            empty_root = os.path.join(tmp, "empty-authority")
            empty = compose_gen.write_scope(empty_root, "team", [])
            self.assertFalse(empty["written"])
            self.assertFalse(os.path.exists(empty_root))

            if os.geteuid() != 0:
                # 1. Existing bind under 0555 parent: .mega2-scope.json succeeds, marker omitted with warning.
                ro_parent = Path(tmp) / "ro-mount"
                ro_pg = ro_parent / "pg"
                ro_pg.mkdir(parents=True)
                ro_parent.chmod(0o555)
                try:
                    ro_auth = Path(tmp) / "secrets" / "roproj"
                    ro_res = compose_gen.write_scope(
                        ro_auth,
                        "roproj",
                        [{"role": "postgres", "host_path": str(ro_pg)}],
                    )
                    self.assertTrue(ro_res["written"])
                    self.assertEqual(ro_res["markers"], [])
                    self.assertEqual(len(ro_res["unwritable_marker_parents"]), 1)
                    self.assertTrue(Path(ro_res["scope_path"]).is_file())
                    self.assertEqual(stat.S_IMODE(Path(ro_res["scope_path"]).stat().st_mode), 0o600)

                    # 2. Missing bind under 0555 parent fails preflight with BIND_PATH_UNCREATABLE.
                    with self.assertRaises(options_schema.ConfigError) as missing_err:
                        compose_gen.validate_scope(
                            Path(tmp) / "secrets" / "ropm",
                            "ropm",
                            [{"role": "postgres", "host_path": str(ro_parent / "missing-pg")}],
                        )
                    self.assertEqual(missing_err.exception.code, "BIND_PATH_UNCREATABLE")
                finally:
                    ro_parent.chmod(0o755)

                # 3. 0333 parent (write+search, no read/list): deterministic direct probe STILL blocks foreign takeover!
                p0333 = Path(tmp) / "parent-0333"
                pg0333 = p0333 / "pg"
                p0333.mkdir(mode=0o755)
                res_d = compose_gen.write_scope(
                    Path(tmp) / "secrets" / "projd",
                    "projd",
                    [{"role": "postgres", "host_path": str(pg0333)}],
                )
                before_bytes = Path(res_d["markers"][0]).read_bytes()
                p0333.chmod(0o333)
                try:
                    with self.assertRaises(options_schema.ConfigError) as err_e:
                        compose_gen.write_scope(
                            Path(tmp) / "secrets" / "proje",
                            "proje",
                            [{"role": "postgres", "host_path": str(pg0333)}],
                        )
                    self.assertEqual(err_e.exception.code, "BIND_OWNERSHIP_CONFLICT")
                finally:
                    p0333.chmod(0o755)
                self.assertEqual(Path(res_d["markers"][0]).read_bytes(), before_bytes)

                # 4. Unrelated unreadable/truncated marker in shared parent does not block another bind dir,
                #    while exact marker for that bind still fails closed and wrong-type sibling scope JSON exits rc=2.
                shared_dir = Path(tmp) / "shared-data"
                shared_dir.mkdir(mode=0o755)
                other_unreadable = shared_dir / ".mega2-owner-postgres-000000000000.json"
                other_unreadable.write_text('{"project": "other"}\n', encoding="utf-8")
                other_unreadable.chmod(0o000)
                other_trunc = shared_dir / ".mega2-owner-redis-111111111111.json"
                other_trunc.write_text("{truncated", encoding="utf-8")
                try:
                    b_pg = shared_dir / "b-pg"
                    b_res = compose_gen.write_scope(
                        Path(tmp) / "secrets" / "sharedproj",
                        "sharedproj",
                        [{"role": "postgres", "host_path": str(b_pg)}],
                    )
                    self.assertTrue(b_res["written"])
                    own_marker = Path(b_res["markers"][0])
                    own_marker.chmod(0o000)
                    try:
                        with self.assertRaises(options_schema.ConfigError) as own_err:
                            compose_gen.validate_scope(
                                Path(tmp) / "secrets" / "sharedproj",
                                "sharedproj",
                                [{"role": "postgres", "host_path": str(b_pg)}],
                            )
                        self.assertEqual(own_err.exception.code, "BIND_OWNERSHIP_CONFLICT")
                    finally:
                        own_marker.chmod(0o600)
                finally:
                    other_unreadable.chmod(0o600)

                valid_auth = str(Path(tmp) / "valid-auth")
                valid_rec = {"role": "postgres", "realpath": str(Path(tmp) / "other-pg"), "dev": 1, "ino": 1}
                bad_cases = [
                    ("bad_empty", {}),
                    ("bad_missing_schema", {"project": "badother", "authority_root": valid_auth, "binds": [dict(valid_rec)]}),
                    ("bad_schema_99", {"authority_schema": 99, "project": "badother", "authority_root": valid_auth, "binds": [dict(valid_rec)]}),
                    ("bad_binds_null", {"authority_schema": 0, "project": "badother", "authority_root": valid_auth, "binds": None}),
                    ("bad_auth_null", {"authority_schema": 0, "project": "badother", "authority_root": None, "binds": []}),
                    ("bad_auth_int", {"authority_schema": 0, "project": "badother", "authority_root": 5, "binds": []}),
                    ("bad_auth_nul", {"authority_schema": 0, "project": "badother", "authority_root": "/tmp/bad\u0000auth", "binds": []}),
                    ("bad_binds_str", {"authority_schema": 0, "project": "badother", "authority_root": valid_auth, "binds": ["x"]}),
                    ("bad_missing_role", {"authority_schema": 0, "project": "badother", "authority_root": valid_auth, "binds": [{"realpath": valid_rec["realpath"], "dev": 1, "ino": 1}]}),
                    ("bad_missing_dev_ino", {"authority_schema": 0, "project": "badother", "authority_root": valid_auth, "binds": [{"role": "postgres", "realpath": valid_rec["realpath"]}]}),
                    ("bad_real_int", {"authority_schema": 0, "project": "badother", "authority_root": valid_auth, "binds": [{"role": "postgres", "realpath": 5, "dev": 1, "ino": 1}]}),
                    ("bad_real_rel", {"authority_schema": 0, "project": "badother", "authority_root": valid_auth, "binds": [{"role": "postgres", "realpath": "relative/path", "dev": 1, "ino": 1}]}),
                    ("bad_real_nul", {"authority_schema": 0, "project": "badother", "authority_root": valid_auth, "binds": [{"role": "postgres", "realpath": "/tmp/bad\u0000path", "dev": 1, "ino": 1}]}),
                    ("bad_real_root", {"authority_schema": 0, "project": "badother", "authority_root": valid_auth, "binds": [{"role": "postgres", "realpath": "/", "dev": 1, "ino": 1}]}),
                ]
                for idx, (label, bad_doc) in enumerate(bad_cases):
                    bad_sec_root = Path(tmp) / f"bad-secrets-{idx}"
                    malformed_sec = bad_sec_root / "secrets" / "badother"
                    malformed_sec.mkdir(parents=True, mode=0o700)
                    (malformed_sec / ".mega2-scope.json").write_text(json.dumps(bad_doc), encoding="utf-8")
                    mal_proc = subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            str(STAGE / "scripts" / "deploy_local" / "py" / "compose_gen.py"),
                            "validate-scope",
                            str(bad_sec_root / "secrets" / "cleanone"),
                            "cleanone",
                            f"postgres={bad_sec_root / 'pg'}",
                        ],
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(mal_proc.returncode, 2, (label, mal_proc.stdout, mal_proc.stderr))
                    self.assertEqual(json.loads(mal_proc.stderr)["error"]["code"], "BIND_OWNERSHIP_CONFLICT", label)

                # 4b. Claude R6 P2-1: Python <=3.13 PermissionError parity on mode 000 parents, secrets dirs,
                #     and unrelated project's bind under now-000 parent (runs under matching sys.executable).
                perm_base = Path(tmp) / "perm000-cases"
                priv_dir = perm_base / "priv"
                (priv_dir / "inner").mkdir(parents=True, mode=0o700)
                priv_dir.chmod(0o000)
                try:
                    uncreatable_proc = subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            str(STAGE / "scripts" / "deploy_local" / "py" / "compose_gen.py"),
                            "validate-scope",
                            str(perm_base / "secrets" / "p1"),
                            "p1",
                            f"postgres={priv_dir / 'inner' / 'pg'}",
                        ],
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(uncreatable_proc.returncode, 2, uncreatable_proc.stderr)
                    self.assertEqual(json.loads(uncreatable_proc.stderr)["error"]["code"], "BIND_PATH_UNCREATABLE")
                finally:
                    priv_dir.chmod(0o700)

                sec000_root = perm_base / "sec000"
                (sec000_root / "secrets" / "own000").mkdir(parents=True, mode=0o700)
                (sec000_root / "secrets" / "own000").chmod(0o000)
                try:
                    own000_proc = subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            str(STAGE / "scripts" / "deploy_local" / "py" / "compose_gen.py"),
                            "validate-scope",
                            str(sec000_root / "secrets" / "own000"),
                            "own000",
                            f"postgres={perm_base / 'pg-unused'}",
                        ],
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(own000_proc.returncode, 2, own000_proc.stderr)
                    self.assertEqual(json.loads(own000_proc.stderr)["error"]["code"], "BIND_OWNERSHIP_CONFLICT")
                finally:
                    (sec000_root / "secrets" / "own000").chmod(0o700)

                (sec000_root / "secrets").chmod(0o000)
                try:
                    secdir000_proc = subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            str(STAGE / "scripts" / "deploy_local" / "py" / "compose_gen.py"),
                            "validate-scope",
                            str(sec000_root / "secrets" / "other"),
                            "other",
                            f"postgres={perm_base / 'pg-unused'}",
                        ],
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(secdir000_proc.returncode, 2, secdir000_proc.stderr)
                    self.assertEqual(json.loads(secdir000_proc.stderr)["error"]["code"], "BIND_OWNERSHIP_CONFLICT")
                finally:
                    (sec000_root / "secrets").chmod(0o700)

                unrel_root = perm_base / "unrelated-000"
                priv_other = unrel_root / "priv-other"
                priv_other_pg = priv_other / "pg"
                priv_other_pg.mkdir(parents=True, mode=0o700)
                compose_gen.write_scope(
                    unrel_root / "secrets" / "proj_a",
                    "proj_a",
                    [{"role": "postgres", "host_path": str(priv_other_pg)}],
                )
                priv_other.chmod(0o000)
                try:
                    for binds_arg in ([], [f"redis={unrel_root / 'proj_b_redis'}"]):
                        proj_b_proc = subprocess.run(
                            [
                                sys.executable,
                                "-I",
                                "-B",
                                str(STAGE / "scripts" / "deploy_local" / "py" / "compose_gen.py"),
                                "validate-scope",
                                str(unrel_root / "secrets" / "proj_b"),
                                "proj_b",
                                *binds_arg,
                            ],
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertEqual(proj_b_proc.returncode, 0, proj_b_proc.stdout + proj_b_proc.stderr)
                finally:
                    priv_other.chmod(0o700)

                # 5. Same DEPLOY_DIR/secrets root with chmod 0555 bind_parent (no sibling marker):
                #    readable sibling blocks takeover, AND chmod 000 sibling secrets dir ALSO fails closed!
                same_root = Path(tmp) / "same-secrets-000"
                ro_shared_parent = same_root / "ro-vol"
                ro_shared_pg = ro_shared_parent / "pg"
                ro_shared_pg.mkdir(parents=True, mode=0o755)
                ro_shared_parent.chmod(0o555)
                try:
                    sec_a = same_root / "secrets" / "a"
                    sec_b = same_root / "secrets" / "b"
                    res_a = compose_gen.write_scope(sec_a, "a", [{"role": "postgres", "host_path": str(ro_shared_pg)}])
                    self.assertTrue(res_a["written"])
                    self.assertEqual(res_a["markers"], [])
                    with self.assertRaises(options_schema.ConfigError) as readable_blk:
                        compose_gen.write_scope(sec_b, "b", [{"role": "postgres", "host_path": str(ro_shared_pg)}])
                    self.assertEqual(readable_blk.exception.code, "BIND_OWNERSHIP_CONFLICT")
                    self.assertFalse(sec_b.exists())
                    sec_a.chmod(0o000)
                    try:
                        proc_b = subprocess.run(
                            [
                                sys.executable,
                                "-I",
                                "-B",
                                str(STAGE / "scripts" / "deploy_local" / "py" / "compose_gen.py"),
                                "write-scope",
                                str(sec_b),
                                "b",
                                f"postgres={ro_shared_pg}",
                            ],
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertEqual(proc_b.returncode, 2, proc_b.stdout + proc_b.stderr)
                        self.assertEqual(json.loads(proc_b.stderr)["error"]["code"], "BIND_OWNERSHIP_CONFLICT")
                        self.assertFalse((sec_b / ".mega2-scope.json").exists())
                    finally:
                        sec_a.chmod(0o700)
                finally:
                    ro_shared_parent.chmod(0o755)

    def test_dl06_owner_marker_outside_pgdata_aliases_and_cross_project_nesting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            authority = root / "secrets" / "team"
            pg = root / "pgdata"
            rs = root / "rustfsdata"
            result = compose_gen.write_scope(
                authority,
                "team",
                [
                    {"role": "postgres", "host_path": str(pg)},
                    {"role": "rustfs", "host_path": str(rs)},
                ],
            )
            payload = json.loads(Path(result["scope_path"]).read_text(encoding="utf-8"))
            self.assertEqual([b["role"] for b in payload["binds"]], ["postgres", "rustfs"])
            real = payload["binds"][0]["realpath"]
            digest = hashlib.sha256(real.encode("utf-8")).hexdigest()[:12]
            marker = result["markers"][0]
            self.assertEqual(os.path.basename(marker), ".mega2-owner-postgres-" + digest + ".json")
            self.assertEqual(os.path.dirname(marker), os.path.dirname(real))
            self.assertNotEqual(os.path.dirname(marker), real)
            self.assertFalse(marker.startswith(real + os.sep))
            self.assertEqual(os.listdir(real), [])

            # Same-owner retry succeeds cleanly.
            retry = compose_gen.write_scope(
                authority,
                "team",
                [{"role": "postgres", "host_path": str(pg)}],
            )
            self.assertTrue(retry["written"])

            # Cross-project exact takeover rejected BEFORE creating second authority dir.
            other_auth = root / "secrets" / "other"
            with self.assertRaises(options_schema.ConfigError) as foreign:
                compose_gen.write_scope(
                    other_auth,
                    "other",
                    [{"role": "postgres", "host_path": str(pg)}],
                )
            self.assertEqual(foreign.exception.code, "BIND_OWNERSHIP_CONFLICT")
            self.assertFalse(other_auth.exists())
            self.assertEqual(json.loads(Path(marker).read_text(encoding="utf-8"))["project"], "team")

            # Case-insensitive filesystem alias (pg vs PGDATA -> PG) is ALSO rejected when samefile holds.
            upper_pg = root / "PGDATA"
            if upper_pg.exists() and os.path.samefile(str(pg), str(upper_pg)):
                upper_auth = root / "secrets" / "upper"
                with self.assertRaises(options_schema.ConfigError) as alias_err:
                    compose_gen.write_scope(
                        upper_auth,
                        "upper",
                        [{"role": "postgres", "host_path": str(upper_pg)}],
                    )
                self.assertEqual(alias_err.exception.code, "BIND_OWNERSHIP_CONFLICT")
                self.assertFalse(upper_auth.exists())

            # Sequential partial-role / cross-project nested bind (only redis at pg/18/docker/redis) fails closed.
            nested_redis = pg / "18" / "docker" / "redis"
            seq_auth = root / "secrets" / "seqproj"
            with self.assertRaises(options_schema.ConfigError) as seq_err:
                compose_gen.write_scope(
                    seq_auth,
                    "seqproj",
                    [{"role": "redis", "host_path": str(nested_redis)}],
                )
            self.assertEqual(seq_err.exception.code, "MARKER_INSIDE_BIND")
            self.assertFalse(seq_auth.exists())
            self.assertFalse((pg / "18").exists())

            # Physical alias containment between /tmp (symlink) and /private/tmp authority/bind is rejected.
            if os.path.islink("/tmp") and os.path.realpath("/tmp") != "/tmp":
                phys_pg = root / "phys-alias"
                phys_pg.mkdir()
                real_phys_pg = os.path.realpath(phys_pg)
                # Map via logical /tmp if under /private/tmp, else via direct symlink.
                sym_alias = root / "alias-dir"
                sym_alias.symlink_to(phys_pg)
                with self.assertRaises(options_schema.ConfigError) as phys_ov:
                    compose_gen.validate_scope(
                        sym_alias / "secrets" / "team",
                        "team",
                        [{"role": "postgres", "host_path": real_phys_pg}],
                    )
                self.assertIn(phys_ov.exception.code, ("MARKER_INSIDE_BIND", "UNSAFE_PATH"))

            # Cross-role containment in single request (both orders) + wizard volume_dir_conflict + env overrides.
            nest_auth = root / "secrets" / "nest"
            nest_pg = root / "pg-parent"
            nest_redis = nest_pg / "18" / "docker" / "redis"
            for order in (
                [{"role": "postgres", "host_path": str(nest_pg)}, {"role": "redis", "host_path": str(nest_redis)}],
                [{"role": "redis", "host_path": str(nest_redis)}, {"role": "postgres", "host_path": str(nest_pg)}],
            ):
                with self.assertRaises(options_schema.ConfigError) as ov:
                    compose_gen.write_scope(nest_auth, "nest", order)
                self.assertIn(ov.exception.code, ("BIND_PATH_OVERLAP", "MARKER_INSIDE_BIND"))
                self.assertFalse(nest_auth.exists())
                self.assertFalse(nest_pg.exists())

            for env_pair in (
                {"MEGA2_POSTGRES_DIR": str(nest_pg), "MEGA2_REDIS_DIR": str(nest_redis)},
                {"MEGA2_REDIS_DIR": str(nest_redis), "MEGA2_POSTGRES_DIR": str(nest_pg)},
            ):
                sh_nest = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                        'VOL_DIR_RUSTFS=""; VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                        'if volume_dir_conflict "$2" VOL_DIR_REDIS; then echo unexpected; exit 9; fi; '
                        'VOL_DIR_POSTGRES="$2"; volume_dir_conflict "$3" VOL_DIR_REDIS || exit 8; '
                        'apply_volume_env_overrides',
                        "bash",
                        str(SCRIPT),
                        str(nest_pg),
                        str(nest_redis),
                    ],
                    env=_env(HOME=str(root), TMPDIR=str(tmp_work), **env_pair),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertNotEqual(sh_nest.returncode, 0)

            # Absent case-insensitive & decomposed Unicode aliases fail preflight BEFORE directory creation.
            if compose_gen._is_case_insensitive_dir(str(root)):
                for label_a, label_b, r_a, r_b in (
                    ("postgres", "redis", "CaseA", "casea"),
                    ("postgres", "redis", "newpg", "NEWPG/18/docker/redis"),
                    ("postgres", "redis", "caf\u00e9", "cafe\u0301"),
                ):
                    abs_auth = root / "secrets" / "caseproj"
                    for fn in (compose_gen.validate_scope, compose_gen.write_scope):
                        with self.assertRaises(options_schema.ConfigError) as c_err:
                            fn(
                                abs_auth,
                                "caseproj",
                                [{"role": label_a, "host_path": str(root / r_a)}, {"role": label_b, "host_path": str(root / r_b)}],
                            )
                        self.assertIn(c_err.exception.code, ("BIND_PATH_OVERLAP", "MARKER_INSIDE_BIND"))
                        self.assertFalse(abs_auth.exists())
                        self.assertFalse((root / r_a.split("/")[0]).exists())
                        self.assertFalse((root / r_b.split("/")[0]).exists())
                with self.assertRaises(options_schema.ConfigError) as z_err:
                    compose_gen.write_scope(root / "Z", "zproj", [{"role": "postgres", "host_path": str(root / "z")}])
                self.assertEqual(z_err.exception.code, "MARKER_INSIDE_BIND")
                self.assertFalse((root / "Z").exists())
                self.assertFalse((root / "z").exists())

            # Reverse nesting AND forward nesting across independent deployment roots both fail closed!
            rev_d1_auth = root / "d1" / "secrets" / "one"
            rev_d2_auth = root / "d2" / "secrets" / "two"
            rev_base = root / "reverse"
            rev_nested_redis = rev_base / "18" / "docker" / "redis"
            res_rev = compose_gen.write_scope(rev_d1_auth, "one", [{"role": "redis", "host_path": str(rev_nested_redis)}])
            self.assertTrue(res_rev["written"])
            with self.assertRaises(options_schema.ConfigError) as rev_err:
                compose_gen.write_scope(rev_d2_auth, "two", [{"role": "postgres", "host_path": str(rev_base)}])
            self.assertEqual(rev_err.exception.code, "MARKER_INSIDE_BIND")
            self.assertFalse(rev_d2_auth.exists())

            fwd_d3_auth = root / "d3" / "secrets" / "one"
            fwd_d4_auth = root / "d4" / "secrets" / "two"
            fwd_base = root / "forward-parent"
            compose_gen.write_scope(fwd_d3_auth, "one", [{"role": "postgres", "host_path": str(fwd_base)}])
            with self.assertRaises(options_schema.ConfigError) as fwd_err:
                compose_gen.write_scope(fwd_d4_auth, "two", [{"role": "redis", "host_path": str(fwd_base / "18" / "docker" / "redis")}])
            self.assertEqual(fwd_err.exception.code, "MARKER_INSIDE_BIND")
            self.assertFalse(fwd_d4_auth.exists())

            # Incomplete descendant inspection (0111 search-only subdir or traversal limit) fails closed before teardown.
            if os.geteuid() != 0:
                enc_root = root / "enclose-incomplete"
                enc_sub = enc_root / "dir"
                enc_inner = enc_sub / "inner"
                enc_d1_auth = root / "inc-d1" / "secrets" / "one"
                enc_d2_auth = root / "inc-d2" / "secrets" / "two"
                compose_gen.write_scope(enc_d1_auth, "one", [{"role": "redis", "host_path": str(enc_inner)}])
                enc_sub.chmod(0o111)
                try:
                    with self.assertRaises(options_schema.ConfigError) as inc_err:
                        compose_gen.write_scope(enc_d2_auth, "two", [{"role": "postgres", "host_path": str(enc_root)}])
                    self.assertEqual(inc_err.exception.code, "BIND_INSPECTION_INCOMPLETE")
                    self.assertFalse(enc_d2_auth.exists())
                finally:
                    enc_sub.chmod(0o755)

            cap_root = root / "enclose-cap"
            for s_idx in range(5):
                (cap_root / f"sub-{s_idx}").mkdir(parents=True)
            cap_auth = root / "cap-d" / "secrets" / "capproj"
            with self.assertRaises(options_schema.ConfigError) as cap_err:
                compose_gen.write_scope(
                    cap_auth,
                    "capproj",
                    [{"role": "postgres", "host_path": str(cap_root)}],
                    max_descendant_dirs=3,
                )
            self.assertEqual(cap_err.exception.code, "BIND_INSPECTION_INCOMPLETE")
            self.assertFalse(cap_auth.exists())

            # Claude R5 P1-1: Already-owned private PGDATA (000 subfolder), large RustFS (>max_descendant_dirs),
            # AND first pre-DL-06 upgrade (only deploy-local.compose.yml bind, no scope/marker yet) succeed cleanly,
            # while a foreign project claiming that private PGDATA still fails closed.
            if os.geteuid() != 0:
                pg_owned = root / "pg-in-use"
                pg_owned_sub = pg_owned / "18" / "docker"
                pg_owned_sub.mkdir(parents=True)
                pg_owned_auth = root / "secrets" / "pgowner"
                compose_gen.write_scope(pg_owned_auth, "pgowner", [{"role": "postgres", "host_path": str(pg_owned)}])
                pg_owned_sub.chmod(0o000)
                try:
                    rerun_owned = compose_gen.write_scope(pg_owned_auth, "pgowner", [{"role": "postgres", "host_path": str(pg_owned)}])
                    self.assertTrue(rerun_owned["written"])
                    with self.assertRaises(options_schema.ConfigError) as foreign_priv:
                        compose_gen.write_scope(
                            root / "secrets" / "pgthief",
                            "pgthief",
                            [{"role": "postgres", "host_path": str(pg_owned)}],
                        )
                    self.assertEqual(foreign_priv.exception.code, "BIND_OWNERSHIP_CONFLICT")
                finally:
                    pg_owned_sub.chmod(0o755)

                # Pre-DL-06 install upgrade (no .mega2-scope.json, no marker, only deploy-local.compose.yml volumes: !override).
                pre_pg = root / "pre-dl06-pg"
                pre_pg_priv = pre_pg / "18" / "docker"
                pre_pg_priv.mkdir(parents=True)
                pre_auth = root / "secrets" / "mega2-linux"
                pre_auth.mkdir(parents=True, mode=0o700)
                (pre_auth / "deploy-local.compose.yml").write_text(
                    "services:\n  postgres:\n    volumes: !override\n      - type: \"bind\"\n"
                    f"        source: {json.dumps(str(pre_pg))}\n"
                    "        target: \"/var/lib/postgresql\"\n",
                    encoding="utf-8",
                )
                pre_pg_priv.chmod(0o000)
                try:
                    upg_ok = compose_gen.write_scope(pre_auth, "mega2-linux", [{"role": "postgres", "host_path": str(pre_pg)}])
                    self.assertTrue(upg_ok["written"])
                    self.assertTrue((pre_auth / ".mega2-scope.json").is_file())
                finally:
                    pre_pg_priv.chmod(0o755)

                # Short-form bind + literal `$` in deploy-local.compose.yml grants ownership ONLY to matching role.
                short_dollar_pg = root / "pre-$SHORT-pg"
                short_priv = short_dollar_pg / "18" / "docker"
                short_priv.mkdir(parents=True)
                short_auth = root / "secrets" / "shortleg"
                short_auth.mkdir(parents=True, mode=0o700)
                (short_auth / "deploy-local.compose.yml").write_text(
                    "services:\n  postgres:\n    volumes:\n"
                    f"      - \"{str(short_dollar_pg).replace('$', '$$')}:/var/lib/postgresql\"\n",
                    encoding="utf-8",
                )
                short_priv.chmod(0o000)
                try:
                    with self.assertRaises(options_schema.ConfigError) as wrong_role:
                        compose_gen.write_scope(short_auth, "shortleg", [{"role": "redis", "host_path": str(short_dollar_pg)}])
                    self.assertEqual(wrong_role.exception.code, "BIND_INSPECTION_INCOMPLETE")
                    self.assertTrue(
                        compose_gen.write_scope(short_auth, "shortleg", [{"role": "postgres", "host_path": str(short_dollar_pg)}])["written"]
                    )
                finally:
                    short_priv.chmod(0o755)

            # Codex R6 P1-1: Owned/pre-DL-06 large tree (10 subdirs, max_descendant_dirs=3) MUST STILL inspect all readable subdirs
            # and reject foreign markers in ANY child (early or late), while allowing clean reruns past the cap.
            cap_owned = root / "rustfs-large"
            cap_owned.mkdir(parents=True)
            for s_idx in range(10):
                (cap_owned / f"bucket-{s_idx}").mkdir(parents=True)
            cap_owned_auth = root / "secrets" / "largeproj"
            cap_owned_auth.mkdir(parents=True, mode=0o700)
            (cap_owned_auth / "deploy-local.compose.yml").write_text(
                "services:\n  rustfs:\n    volumes: !override\n      - type: \"bind\"\n"
                f"        source: {json.dumps(str(cap_owned))}\n"
                "        target: \"/data\"\n",
                encoding="utf-8",
            )
            for idx_late, sub_name in enumerate(("bucket-0", "bucket-9")):
                late_redis = cap_owned / sub_name / "redis"
                late_auth = root / "late-d" / "secrets" / f"lateredis{idx_late}"
                compose_gen.write_scope(late_auth, f"lateredis{idx_late}", [{"role": "redis", "host_path": str(late_redis)}])
                with self.assertRaises(options_schema.ConfigError) as late_err:
                    compose_gen.write_scope(
                        cap_owned_auth,
                        "largeproj",
                        [{"role": "rustfs", "host_path": str(cap_owned)}],
                        max_descendant_dirs=3,
                    )
                self.assertEqual(late_err.exception.code, "MARKER_INSIDE_BIND")
                self.assertFalse((cap_owned_auth / ".mega2-scope.json").exists())
                (cap_owned / sub_name / "redis").rmdir()
                for mf in (cap_owned / sub_name).glob(".mega2-owner-*"):
                    mf.unlink()
            first_large = compose_gen.write_scope(
                cap_owned_auth,
                "largeproj",
                [{"role": "rustfs", "host_path": str(cap_owned)}],
                max_descendant_dirs=3,
            )
            self.assertTrue(first_large["written"])
            before_scope = (cap_owned_auth / ".mega2-scope.json").read_bytes()
            injected_late = cap_owned / "bucket-9" / ".mega2-owner-redis-deadbeef1234.json"
            injected_late.write_text('{"project":"other","role":"redis"}\n', encoding="utf-8")
            with self.assertRaises(options_schema.ConfigError) as owned_late_err:
                compose_gen.write_scope(
                    cap_owned_auth,
                    "largeproj",
                    [{"role": "rustfs", "host_path": str(cap_owned)}],
                    max_descendant_dirs=3,
                )
            self.assertEqual(owned_late_err.exception.code, "MARKER_INSIDE_BIND")
            self.assertEqual((cap_owned_auth / ".mega2-scope.json").read_bytes(), before_scope)
            injected_late.unlink()
            cap_rerun = compose_gen.write_scope(
                cap_owned_auth,
                "largeproj",
                [{"role": "rustfs", "host_path": str(cap_owned)}],
                max_descendant_dirs=3,
            )
            self.assertTrue(cap_rerun["written"])

            # Codex R6 P1-2: Replaced directory (mv oldpg orig && mv swap oldpg -> different inode) with 0111 subdir
            # must NOT inherit stale owner's private-tree exemption (neither via marker/scope nor via deploy-local.compose.yml).
            if os.geteuid() != 0:
                old_pg = root / "rep-oldpg"
                orig_pg = root / "rep-orig"
                swap_root = root / "rep-swap"
                swap_dir = swap_root / "dir"
                swap_inner = swap_dir / "inner"
                rep_auth1 = root / "rep-d1" / "secrets" / "repone"
                rep_auth2 = root / "rep-d2" / "secrets" / "reptwo"
                res_rep1 = compose_gen.write_scope(rep_auth1, "repone", [{"role": "postgres", "host_path": str(old_pg)}])
                compose_gen.write_scope(rep_auth2, "reptwo", [{"role": "redis", "host_path": str(swap_inner)}])
                marker_rep1_bytes = Path(res_rep1["markers"][0]).read_bytes()
                scope_rep1_bytes = Path(res_rep1["scope_path"]).read_bytes()
                old_pg.rename(orig_pg)
                swap_root.rename(old_pg)
                (old_pg / "dir").chmod(0o111)
                try:
                    for with_override in (False, True):
                        if with_override:
                            (rep_auth1 / "deploy-local.compose.yml").write_text(
                                "services:\n  postgres:\n    volumes:\n"
                                f"      - \"{old_pg}:/var/lib/postgresql\"\n",
                                encoding="utf-8",
                            )
                        with self.assertRaises(options_schema.ConfigError) as rep_err:
                            compose_gen.write_scope(rep_auth1, "repone", [{"role": "postgres", "host_path": str(old_pg)}])
                        self.assertEqual(rep_err.exception.code, "BIND_INSPECTION_INCOMPLETE")
                        self.assertIn("inode", str(rep_err.exception))
                        self.assertIn(res_rep1["markers"][0], str(rep_err.exception))
                        self.assertIn(res_rep1["scope_path"], str(rep_err.exception))
                        self.assertEqual(Path(res_rep1["markers"][0]).read_bytes(), marker_rep1_bytes)
                        self.assertEqual(Path(res_rep1["scope_path"]).read_bytes(), scope_rep1_bytes)
                finally:
                    (old_pg / "dir").chmod(0o755)

            # Placing authority_root / DEPLOY_DIR inside an existing bind fails closed even with disjoint or empty binds.
            p3_auth = root / "p3-dep" / "secrets" / "three"
            p3_pg = root / "p3-pg"
            compose_gen.write_scope(p3_auth, "three", [{"role": "postgres", "host_path": str(p3_pg)}])
            nested_deploy_auth = p3_pg / "18" / "docker" / "deploy" / "secrets" / "four"
            disjoint_redis = root / "p4-disjoint-redis"
            for bad_binds in ([], [{"role": "redis", "host_path": str(disjoint_redis)}]):
                with self.assertRaises(options_schema.ConfigError) as auth_nest_err:
                    compose_gen.write_scope(nested_deploy_auth, "four", bad_binds)
                self.assertEqual(auth_nest_err.exception.code, "MARKER_INSIDE_BIND")
                self.assertFalse((p3_pg / "18").exists())
            reval_p3 = compose_gen.validate_scope(p3_auth, "three", [{"role": "postgres", "host_path": str(p3_pg)}])
            self.assertTrue(reval_p3["valid"])
            self.assertTrue(compose_gen._paths_overlap(str(root / "same"), str(root / "same" / "sub")))

            # Renaming a project's own directory preserves same-owner rebind while still blocking foreign takeover.
            mv_parent = root / "mv-root"
            mv_parent.mkdir()
            mv_pg = mv_parent / "pg-old"
            mv_pg_new = mv_parent / "pg-new"
            mv_auth = root / "secrets" / "mvproj"
            compose_gen.write_scope(mv_auth, "mvproj", [{"role": "postgres", "host_path": str(mv_pg)}])
            mv_pg.rename(mv_pg_new)
            mv_ok = compose_gen.write_scope(mv_auth, "mvproj", [{"role": "postgres", "host_path": str(mv_pg_new)}])
            self.assertTrue(mv_ok["written"])
            with self.assertRaises(options_schema.ConfigError) as mv_foreign:
                compose_gen.write_scope(root / "secrets" / "mvother", "mvother", [{"role": "postgres", "host_path": str(mv_pg_new)}])
            self.assertEqual(mv_foreign.exception.code, "BIND_OWNERSHIP_CONFLICT")

            # Codex R7 P1-1: Same project with 0555 parent (scope-only postgres record) cannot nest or overwrite via redis.
            if os.geteuid() != 0:
                ro_parent = root / "ro-cross-role"
                ro_pg = ro_parent / "pg"
                ro_pg.mkdir(parents=True)
                cross_auth = root / "cross-role-dep" / "secrets" / "one"
                ro_parent.chmod(0o555)
                try:
                    ro_res = compose_gen.write_scope(cross_auth, "one", [{"role": "postgres", "host_path": str(ro_pg)}])
                    self.assertTrue(ro_res["written"])
                    self.assertEqual(ro_res["markers"], [])
                    ro_scope_bytes = Path(ro_res["scope_path"]).read_bytes()
                    nested_redis = ro_pg / "18" / "docker" / "redis"
                    for fn in (compose_gen.validate_scope, compose_gen.write_scope):
                        with self.assertRaises(options_schema.ConfigError) as nest_own:
                            fn(cross_auth, "one", [{"role": "redis", "host_path": str(nested_redis)}])
                        self.assertEqual(nest_own.exception.code, "MARKER_INSIDE_BIND")
                        with self.assertRaises(options_schema.ConfigError) as eq_own:
                            fn(cross_auth, "one", [{"role": "redis", "host_path": str(ro_pg)}])
                        self.assertEqual(eq_own.exception.code, "BIND_OWNERSHIP_CONFLICT")
                    self.assertFalse((ro_pg / "18").exists())
                    self.assertEqual(Path(ro_res["scope_path"]).read_bytes(), ro_scope_bytes)

                    tmpw_dir = root / "tmpw"
                    tmpw_dir.mkdir(mode=0o700, exist_ok=True)
                    bundled_nest = subprocess.run(
                        [
                            _bash(),
                            "-c",
                            'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                            'AUTHORITY_ROOT="$2"; PROJECT=one; VOL_DIR_POSTGRES=""; VOL_DIR_REDIS="$3"; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                            'dl06_validate_scope_evidence 0',
                            "bash",
                            str(SCRIPT),
                            str(cross_auth),
                            str(nested_redis),
                        ],
                        env=_env(HOME=str(root / "home"), TMPDIR=str(tmpw_dir)),
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(bundled_nest.returncode, 2, bundled_nest.stdout)
                    self.assertEqual(json.loads(bundled_nest.stderr)["error"]["code"], "MARKER_INSIDE_BIND")
                    self.assertFalse((ro_pg / "18").exists())
                    self.assertEqual(Path(ro_res["scope_path"]).read_bytes(), ro_scope_bytes)
                finally:
                    ro_parent.chmod(0o755)

            # Codex R7 P1-2: Moving a bind between parents blocks foreign takeover, nesting, and parent enclosure before republish.
            xmv_root = root / "xmove"
            (xmv_root / "a").mkdir(parents=True)
            (xmv_root / "b").mkdir(parents=True)
            xmv_old = xmv_root / "a" / "pg"
            xmv_new = xmv_root / "b" / "pg"
            xmv_secrets = xmv_root / "dep" / "secrets"
            xmv_auth1 = xmv_secrets / "one"
            xmv_auth2 = xmv_secrets / "two"
            xmv_r1 = compose_gen.write_scope(xmv_auth1, "one", [{"role": "postgres", "host_path": str(xmv_old)}])
            xmv_old_scope = Path(xmv_r1["scope_path"]).read_bytes()
            xmv_old_marker = Path(xmv_r1["markers"][0]).read_bytes()
            xmv_old.rename(xmv_new)
            for foreign_binds, exp_code in (
                ([{"role": "postgres", "host_path": str(xmv_new)}], "BIND_OWNERSHIP_CONFLICT"),
                ([{"role": "redis", "host_path": str(xmv_new / "18" / "docker" / "redis")}], "MARKER_INSIDE_BIND"),
                ([{"role": "rustfs", "host_path": str(xmv_root / "b")}], "MARKER_INSIDE_BIND"),
            ):
                for fn in (compose_gen.validate_scope, compose_gen.write_scope):
                    with self.assertRaises(options_schema.ConfigError) as xmv_err:
                        fn(xmv_auth2, "two", foreign_binds)
                    self.assertEqual(xmv_err.exception.code, exp_code)
            self.assertFalse(xmv_auth2.exists())
            self.assertFalse((xmv_new / "18").exists())
            self.assertEqual(list((xmv_root / "b").glob(".mega2-owner-*")), [])
            self.assertEqual(Path(xmv_r1["scope_path"]).read_bytes(), xmv_old_scope)
            self.assertEqual(Path(xmv_r1["markers"][0]).read_bytes(), xmv_old_marker)
            self.assertTrue(compose_gen.write_scope(xmv_auth1, "one", [{"role": "postgres", "host_path": str(xmv_new)}])["written"])

            # Claude R7 P1-1: Remount st_dev renumbering keeps same-path inode ownership; live sibling realpath defeats dev swap.
            if os.geteuid() != 0:
                rm_pg = root / "rm-pg"
                rm_pg_sub = rm_pg / "18" / "docker"
                rm_pg_sub.mkdir(parents=True)
                rm_rd = root / "rm-rd"
                rm_rd.mkdir(parents=True)
                rm_auth = root / "rm-dep" / "secrets" / "rmone"
                rm_res = compose_gen.write_scope(
                    rm_auth,
                    "rmone",
                    [{"role": "postgres", "host_path": str(rm_pg)}, {"role": "rustfs", "host_path": str(rm_rd)}],
                )
                for r_idx in range(10):
                    (rm_rd / f"part-{r_idx}").mkdir(parents=True)
                rm_scope_p = Path(rm_res["scope_path"])
                rm_scope_doc = json.loads(rm_scope_p.read_text(encoding="utf-8"))
                for rec in rm_scope_doc["binds"]:
                    rec["dev"] = int(rec["dev"]) + 42
                    rec["st_dev"] = int(rec["st_dev"]) + 42
                rm_scope_p.write_text(json.dumps(rm_scope_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                for mp_str in rm_res["markers"]:
                    mp = Path(mp_str)
                    mdoc = json.loads(mp.read_text(encoding="utf-8"))
                    mdoc["dev"] = int(mdoc["dev"]) + 42
                    mp.write_text(json.dumps(mdoc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                rm_pg_sub.chmod(0o111)
                try:
                    self.assertTrue(
                        compose_gen.validate_scope(
                            rm_auth,
                            "rmone",
                            [{"role": "postgres", "host_path": str(rm_pg)}, {"role": "rustfs", "host_path": str(rm_rd)}],
                            max_descendant_dirs=3,
                        )["valid"]
                    )
                    self.assertTrue(
                        compose_gen.write_scope(
                            rm_auth,
                            "rmone",
                            [{"role": "postgres", "host_path": str(rm_pg)}, {"role": "rustfs", "host_path": str(rm_rd)}],
                            max_descendant_dirs=3,
                        )["written"]
                    )
                finally:
                    rm_pg_sub.chmod(0o755)

            v_root = root / "v-mounts"
            v_pg = v_root / "pg"
            v_rd = v_root / "rd"
            v_res1 = compose_gen.write_scope(root / "v-dep" / "secrets" / "vone", "vone", [{"role": "postgres", "host_path": str(v_pg)}])
            v_res2 = compose_gen.write_scope(root / "v-dep" / "secrets" / "vtwo", "vtwo", [{"role": "redis", "host_path": str(v_rd)}])
            pg_phys = compose_gen._canonical_physical_path(str(v_pg))
            rd_phys = compose_gen._canonical_physical_path(str(v_rd))
            pg_st = os.stat(pg_phys)
            rd_st = os.stat(rd_phys)
            # Even when swapped st_dev makes candidate (dev, ino) match another marker's fields,
            # live rd_phys keeping its own inode proves it did not move to pg_phys.
            self.assertEqual(
                compose_gen._record_matches_live_dir(
                    rd_phys,
                    int(pg_st.st_dev),
                    int(rd_st.st_ino),
                    pg_phys,
                    (int(pg_st.st_dev), int(rd_st.st_ino), None, None),
                ),
                (False, False, False),
            )
            rd_marker = Path(v_res2["markers"][0])
            rd_mdoc = json.loads(rd_marker.read_text(encoding="utf-8"))
            rd_mdoc["dev"] = int(pg_st.st_dev)
            rd_marker.write_text(json.dumps(rd_mdoc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            self.assertTrue(
                compose_gen.validate_scope(root / "v-dep" / "secrets" / "vone", "vone", [{"role": "postgres", "host_path": str(v_pg)}])["valid"]
            )
            self.assertTrue(
                compose_gen.validate_scope(root / "v-dep" / "secrets" / "vtwo", "vtwo", [{"role": "redis", "host_path": str(v_rd)}])["valid"]
            )

            # Codex R8 P1-1: Moving between parents combined with st_dev remount renumbering still blocks foreign claim,
            # nesting, and parent enclosure when fs_id matches, while letting original owner republish cleanly.
            mvrem_root = root / "mv-remount"
            (mvrem_root / "a").mkdir(parents=True)
            (mvrem_root / "b").mkdir(parents=True)
            mvrem_old = mvrem_root / "a" / "pg"
            mvrem_new = mvrem_root / "b" / "pg"
            mvrem_secrets = mvrem_root / "dep" / "secrets"
            mvrem_auth1 = mvrem_secrets / "one"
            mvrem_auth2 = mvrem_secrets / "two"
            mvrem_r1 = compose_gen.write_scope(mvrem_auth1, "one", [{"role": "postgres", "host_path": str(mvrem_old)}])
            mvrem_scope_p = Path(mvrem_r1["scope_path"])
            mvrem_doc = json.loads(mvrem_scope_p.read_text(encoding="utf-8"))
            if "fs_id" in mvrem_doc["binds"][0]:
                for b in mvrem_doc["binds"]:
                    b["dev"] = int(b["dev"]) + 99
                    b["st_dev"] = int(b["st_dev"]) + 99
                mvrem_scope_p.write_text(json.dumps(mvrem_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                mvrem_m = Path(mvrem_r1["markers"][0])
                mvrem_mdoc = json.loads(mvrem_m.read_text(encoding="utf-8"))
                mvrem_mdoc["dev"] = int(mvrem_mdoc["dev"]) + 99
                mvrem_m.write_text(json.dumps(mvrem_mdoc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                mvrem_old.rename(mvrem_new)
                for foreign_binds, exp_code in (
                    ([{"role": "postgres", "host_path": str(mvrem_new)}], "BIND_OWNERSHIP_CONFLICT"),
                    ([{"role": "redis", "host_path": str(mvrem_new / "18" / "docker" / "redis")}], "MARKER_INSIDE_BIND"),
                    ([{"role": "rustfs", "host_path": str(mvrem_root / "b")}], "MARKER_INSIDE_BIND"),
                ):
                    for fn in (compose_gen.validate_scope, compose_gen.write_scope):
                        with self.assertRaises(options_schema.ConfigError) as mvrem_err:
                            fn(mvrem_auth2, "two", foreign_binds)
                        self.assertEqual(mvrem_err.exception.code, exp_code)
                        if exp_code == "MARKER_INSIDE_BIND":
                            self.assertIn("remove stale ownership evidence", str(mvrem_err.exception))
                self.assertFalse(mvrem_auth2.exists())
                self.assertTrue(compose_gen.write_scope(mvrem_auth1, "one", [{"role": "postgres", "host_path": str(mvrem_new)}])["written"])

            # Codex R8 P1-2: Switching to disjoint binds under 0555 parent retains prior PGDATA protection in retained_binds;
            # writable parent relies on sibling marker and empty binds leaves scope untouched.
            if os.geteuid() != 0:
                dis_ro = root / "disjoint-ro"
                dis_pg = dis_ro / "pg"
                (dis_pg / "18" / "docker").mkdir(parents=True)
                (dis_pg / "PG_VERSION").write_text("18\n", encoding="utf-8")
                dis_rustfs = root / "disjoint-rustfs"
                dis_rustfs.mkdir()
                dis_secrets = root / "disjoint-dep" / "secrets"
                dis_auth1 = dis_secrets / "one"
                dis_auth2 = dis_secrets / "two"
                dis_ro.chmod(0o555)
                try:
                    compose_gen.write_scope(dis_auth1, "one", [{"role": "postgres", "host_path": str(dis_pg)}])
                    # Empty-binds write_scope leaves prior scope untouched.
                    empty_res = compose_gen.write_scope(dis_auth1, "one", [])
                    self.assertFalse(empty_res["written"])
                    # Disjoint rustfs write preserves postgres inside retained_binds.
                    dis_res = compose_gen.write_scope(dis_auth1, "one", [{"role": "rustfs", "host_path": str(dis_rustfs)}])
                    self.assertTrue(dis_res["written"])
                    dis_doc = json.loads(Path(dis_res["scope_path"]).read_text(encoding="utf-8"))
                    self.assertEqual([b["role"] for b in dis_doc["binds"]], ["rustfs"])
                    self.assertEqual([b["role"] for b in dis_doc.get("retained_binds", [])], ["postgres"])
                    for checker_auth, checker_proj in ((dis_auth1, "one"), (dis_auth2, "two")):
                        for fn in (compose_gen.validate_scope, compose_gen.write_scope):
                            with self.assertRaises(options_schema.ConfigError) as ret_nest:
                                fn(checker_auth, checker_proj, [{"role": "redis", "host_path": str(dis_pg / "18" / "docker" / "redis")}])
                            self.assertEqual(ret_nest.exception.code, "MARKER_INSIDE_BIND")
                            with self.assertRaises(options_schema.ConfigError) as ret_eq:
                                fn(checker_auth, checker_proj, [{"role": "redis", "host_path": str(dis_pg)}])
                            self.assertEqual(ret_eq.exception.code, "BIND_OWNERSHIP_CONFLICT")
                    self.assertFalse((dis_pg / "18" / "docker" / "redis").exists())
                    self.assertEqual((dis_pg / "PG_VERSION").read_text(encoding="utf-8"), "18\n")
                finally:
                    dis_ro.chmod(0o755)
                # Writable-parent disjoint switch preserves identity_only in retained_binds so moving later is still caught,
                # and owner recovery retires retained_binds cleanly.
                w_parent = root / "dis-w-wrap"
                w_parent_other = root / "dis-w-wrap-2"
                w_parent.mkdir()
                w_parent_other.mkdir()
                w_pg = w_parent / "pg"
                w_pg_moved = w_parent_other / "pg"
                w_rd = root / "dis-w-rd"
                w_auth = root / "dis-w-dep" / "secrets" / "wone"
                w_other = root / "dis-w-dep" / "secrets" / "wtwo"
                compose_gen.write_scope(w_auth, "wone", [{"role": "postgres", "host_path": str(w_pg)}])
                w_dis = compose_gen.write_scope(w_auth, "wone", [{"role": "rustfs", "host_path": str(w_rd)}])
                w_doc = json.loads(Path(w_dis["scope_path"]).read_text(encoding="utf-8"))
                self.assertEqual([b["role"] for b in w_doc.get("retained_binds", [])], ["postgres"])
                self.assertIs(w_doc["retained_binds"][0].get("identity_only"), True)
                w_pg.rename(w_pg_moved)
                for bad_w, exp_w in (
                    ([{"role": "postgres", "host_path": str(w_pg_moved)}], "BIND_OWNERSHIP_CONFLICT"),
                    ([{"role": "redis", "host_path": str(w_pg_moved / "18" / "docker" / "redis")}], "MARKER_INSIDE_BIND"),
                    ([{"role": "mega2", "host_path": str(w_parent_other)}], "MARKER_INSIDE_BIND"),
                ):
                    with self.assertRaises(options_schema.ConfigError) as w_mv_err:
                        compose_gen.write_scope(w_other, "wtwo", bad_w)
                    self.assertEqual(w_mv_err.exception.code, exp_w)
                w_rec = compose_gen.write_scope(
                    w_auth, "wone", [{"role": "postgres", "host_path": str(w_pg_moved)}, {"role": "rustfs", "host_path": str(w_rd)}]
                )
                w_rec_doc = json.loads(Path(w_rec["scope_path"]).read_text(encoding="utf-8"))
                self.assertIsNone(w_rec_doc.get("retained_binds"))

            # Codex R9 P1-1: Requesting moved role at its old missing/recreated path cannot disable protection of moved data.
            r9c1_root = root / "r9-c1"
            (r9c1_root / "a").mkdir(parents=True)
            (r9c1_root / "b").mkdir(parents=True)
            r9c1_old = r9c1_root / "a" / "pg"
            r9c1_new = r9c1_root / "b" / "pg"
            (r9c1_old / "18" / "docker").mkdir(parents=True)
            (r9c1_old / "18" / "docker" / "PG_VERSION").write_text("18\n", encoding="utf-8")
            r9c1_auth = r9c1_root / "dep" / "secrets" / "one"
            r9c1_first = compose_gen.write_scope(r9c1_auth, "one", [{"role": "postgres", "host_path": str(r9c1_old)}])
            r9c1_scope_bytes = Path(r9c1_first["scope_path"]).read_bytes()
            r9c1_old.rename(r9c1_new)
            r9c1_binds = [
                {"role": "postgres", "host_path": str(r9c1_old)},
                {"role": "redis", "host_path": str(r9c1_new / "18" / "docker" / "redis")},
            ]
            for recreate_old in (False, True):
                if recreate_old:
                    r9c1_old.mkdir(parents=True, exist_ok=True)
                for fn in (compose_gen.validate_scope, compose_gen.write_scope):
                    with self.assertRaises(options_schema.ConfigError) as r9c1_err:
                        fn(r9c1_auth, "one", r9c1_binds)
                    self.assertEqual(r9c1_err.exception.code, "MARKER_INSIDE_BIND")
                if not recreate_old:
                    self.assertFalse(r9c1_old.exists())
                self.assertFalse((r9c1_new / "18" / "docker" / "redis").exists())
                self.assertEqual(list((r9c1_new / "18" / "docker").glob(".mega2-owner-*")), [])
                self.assertEqual(Path(r9c1_first["scope_path"]).read_bytes(), r9c1_scope_bytes)

            # Codex R9 P1-2 & Claude R9 P2-2: Move THEN disjoint switch (writable and 0555 parents), plus detached disk.
            if os.geteuid() != 0:
                for ro_first in (False, True):
                    case_r = root / f"r9-c2-{int(ro_first)}"
                    pa = case_r / "a"
                    pb = case_r / "b"
                    pa.mkdir(parents=True)
                    pb.mkdir(parents=True)
                    p_old = pa / "pg"
                    p_new = pb / "pg"
                    (p_old / "18" / "docker").mkdir(parents=True)
                    store_dir = case_r / "store"
                    sec_dir = case_r / "dep" / "secrets"
                    a1 = sec_dir / "one"
                    a2 = sec_dir / "two"
                    if ro_first:
                        pa.chmod(0o555)
                    try:
                        compose_gen.write_scope(a1, "one", [{"role": "postgres", "host_path": str(p_old)}])
                    finally:
                        if ro_first:
                            pa.chmod(0o755)
                    p_old.rename(p_new)
                    compose_gen.write_scope(a1, "one", [{"role": "rustfs", "host_path": str(store_dir)}])
                    for fb, ec in (
                        ([{"role": "postgres", "host_path": str(p_new)}], "BIND_OWNERSHIP_CONFLICT"),
                        ([{"role": "redis", "host_path": str(p_new / "18" / "docker" / "redis")}], "MARKER_INSIDE_BIND"),
                        ([{"role": "rustfs", "host_path": str(pb)}], "MARKER_INSIDE_BIND"),
                    ):
                        with self.assertRaises(options_schema.ConfigError) as mv_dis_err:
                            compose_gen.write_scope(a2, "two", fb)
                        self.assertEqual(mv_dis_err.exception.code, ec)
                    self.assertFalse(a2.exists())
                    if ro_first:
                        p_old.mkdir()
                        try:
                            self.assertTrue(
                                compose_gen.validate_scope(a2, "two", [{"role": "postgres", "host_path": str(p_old)}])["valid"]
                            )
                        finally:
                            p_old.rmdir()
                    self.assertTrue(
                        compose_gen.write_scope(
                            a1, "one", [{"role": "postgres", "host_path": str(p_new)}, {"role": "rustfs", "host_path": str(store_dir)}]
                        )["written"]
                    )
                    re_doc = json.loads((a1 / ".mega2-scope.json").read_text(encoding="utf-8"))
                    self.assertIsNone(re_doc.get("retained_binds"))

                # Detached disk under 0555 parent: temporarily ENOENT during disjoint write, then reattached.
                det_root = root / "r9-detached"
                det_ro = det_root / "ro"
                det_pg = det_ro / "pg"
                (det_pg / "18" / "docker").mkdir(parents=True)
                det_hold = det_root / "detached-disk-pg"
                det_store = det_root / "store"
                det_a1 = det_root / "dep" / "secrets" / "one"
                det_a2 = det_root / "dep" / "secrets" / "two"
                det_ro.chmod(0o555)
                try:
                    compose_gen.write_scope(det_a1, "one", [{"role": "postgres", "host_path": str(det_pg)}])
                finally:
                    det_ro.chmod(0o755)
                det_pg.rename(det_hold)
                det_ro.chmod(0o555)
                try:
                    compose_gen.write_scope(det_a1, "one", [{"role": "rustfs", "host_path": str(det_store)}])
                finally:
                    det_ro.chmod(0o755)
                det_hold.rename(det_pg)
                det_ro.chmod(0o555)
                try:
                    for fb, ec in (
                        ([{"role": "redis", "host_path": str(det_pg)}], "BIND_OWNERSHIP_CONFLICT"),
                        ([{"role": "redis", "host_path": str(det_pg / "18" / "docker" / "redis")}], "MARKER_INSIDE_BIND"),
                        ([{"role": "rustfs", "host_path": str(det_ro)}], "MARKER_INSIDE_BIND"),
                    ):
                        with self.assertRaises(options_schema.ConfigError) as det_err:
                            compose_gen.write_scope(det_a2, "two", fb)
                        self.assertEqual(det_err.exception.code, ec)
                finally:
                    det_ro.chmod(0o755)

            # Claude R8 P1-1: Reused inode with newer birth or distinct fs_id never masquerades as moved directory.
            reuse_parent = root / "inode-reuse"
            reuse_live = reuse_parent / "fresh-pg"
            reuse_live.mkdir(parents=True)
            reuse_live_phys = compose_gen._canonical_physical_path(str(reuse_live))
            reuse_ident = compose_gen._stat_dir_identity(reuse_live_phys)
            reuse_dev, reuse_ino, reuse_fs, reuse_birth = reuse_ident
            if reuse_birth is not None:
                gone_path = compose_gen._canonical_physical_path(str(reuse_parent / "deleted-old"))
                own_reuse_auth = root / "reuse-dep" / "secrets" / "ownreuse"
                sib_reuse_auth = root / "reuse-dep" / "secrets" / "otherreuse"
                own_reuse_auth.mkdir(parents=True, mode=0o700)
                sib_reuse_auth.mkdir(parents=True, mode=0o700)
                old_rec = {
                    "role": "redis",
                    "realpath": gone_path,
                    "dev": reuse_dev,
                    "ino": reuse_ino,
                    "birth": max(0, reuse_birth - 1_000_000_000),
                }
                if reuse_fs is not None:
                    old_rec["fs_id"] = reuse_fs
                (own_reuse_auth / ".mega2-scope.json").write_text(
                    json.dumps(
                        {
                            "authority_schema": 0,
                            "authority_root": compose_gen._canonical_physical_path(str(own_reuse_auth)),
                            "project": "ownreuse",
                            "binds": [old_rec],
                        }
                    ),
                    encoding="utf-8",
                )
                (sib_reuse_auth / ".mega2-scope.json").write_text(
                    json.dumps(
                        {
                            "authority_schema": 0,
                            "authority_root": compose_gen._canonical_physical_path(str(sib_reuse_auth)),
                            "project": "otherreuse",
                            "binds": [dict(old_rec, role="postgres")],
                        }
                    ),
                    encoding="utf-8",
                )
                sibling_stale_marker = reuse_parent / f".mega2-owner-postgres-{hashlib.sha256(gone_path.encode('utf-8')).hexdigest()[:12]}.json"
                sibling_stale_marker.write_text(
                    json.dumps(
                        {
                            "authority_schema": 0,
                            "authority_root": compose_gen._canonical_physical_path(str(sib_reuse_auth)),
                            "dev": reuse_dev,
                            "ino": reuse_ino,
                            "birth": max(0, reuse_birth - 1_000_000_000),
                            "fs_id": reuse_fs,
                            "project": "otherreuse",
                            "realpath": gone_path,
                            "role": "postgres",
                        }
                    ),
                    encoding="utf-8",
                )
                self.assertTrue(
                    compose_gen.write_scope(own_reuse_auth, "ownreuse", [{"role": "postgres", "host_path": str(reuse_live)}])["written"]
                )
                enclose_parent = root / "enclose-reuse"
                enclose_child = enclose_parent / "bucket-new"
                enclose_child.mkdir(parents=True)
                enc_child_ident = compose_gen._stat_dir_identity(compose_gen._canonical_physical_path(str(enclose_child)))
                enc_dep_auth = root / "reuse-dep" / "secrets" / "enclosegone"
                enc_dep_auth.mkdir(parents=True, mode=0o700)
                (enc_dep_auth / ".mega2-scope.json").write_text(
                    json.dumps(
                        {
                            "authority_schema": 0,
                            "authority_root": compose_gen._canonical_physical_path(str(enc_dep_auth)),
                            "project": "enclosegone",
                            "binds": [
                                {
                                    "role": "postgres",
                                    "realpath": gone_path,
                                    "dev": enc_child_ident[0],
                                    "ino": enc_child_ident[1],
                                    "birth": max(0, enc_child_ident[3] - 1_000_000_000),
                                    "fs_id": enc_child_ident[2],
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                self.assertTrue(
                    compose_gen.write_scope(root / "reuse-dep" / "secrets" / "enclose", "enclose", [{"role": "rustfs", "host_path": str(enclose_parent)}])["written"]
                )
            if reuse_fs is not None:
                disk_b_live = root / "disk-b-live" / "pg"
                disk_b_live.mkdir(parents=True)
                disk_b_ident = compose_gen._stat_dir_identity(compose_gen._canonical_physical_path(str(disk_b_live)))
                gone_disk = compose_gen._canonical_physical_path(str(root / "disk-a-gone" / "pg"))
                disk_auth_a = root / "disk-dep" / "secrets" / "diska"
                disk_auth_b = root / "disk-dep" / "secrets" / "diskb"
                disk_auth_a.mkdir(parents=True, mode=0o700)
                (disk_auth_a / ".mega2-scope.json").write_text(
                    json.dumps(
                        {
                            "authority_schema": 0,
                            "authority_root": compose_gen._canonical_physical_path(str(disk_auth_a)),
                            "project": "diska",
                            "binds": [
                                {
                                    "role": "postgres",
                                    "realpath": gone_disk,
                                    "dev": disk_b_ident[0],
                                    "ino": disk_b_ident[1],
                                    "fs_id": "vol:00000000-0000-0000-0000-000000000001",
                                    "birth": None,
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                self.assertTrue(
                    compose_gen.write_scope(disk_auth_b, "diskb", [{"role": "postgres", "host_path": str(disk_b_live)}])["written"]
                )

            # Claude R8 small notes: own-bind check for deployment.deploy_dir & same-role nested overlap.
            self_auth_parent = root / "self-auth" / "pg"
            self_own_auth = self_auth_parent / "dep" / "secrets" / "selfone"
            self_ext_auth = root / "self-auth" / "secrets" / "selfone"
            compose_gen.write_scope(self_ext_auth, "selfone", [{"role": "postgres", "host_path": str(self_auth_parent)}])
            with self.assertRaises(options_schema.ConfigError) as own_same_nest:
                compose_gen.validate_scope(self_ext_auth, "selfone", [{"role": "postgres", "host_path": str(self_auth_parent / "sub")}])
            self.assertEqual(own_same_nest.exception.code, "MARKER_INSIDE_BIND")
            (self_own_auth).mkdir(parents=True, mode=0o700)
            (self_own_auth / ".mega2-scope.json").write_text(
                json.dumps(
                    {
                        "authority_schema": 0,
                        "authority_root": compose_gen._canonical_physical_path(str(self_own_auth)),
                        "project": "selfone",
                        "binds": [
                            {
                                "role": "postgres",
                                "realpath": compose_gen._canonical_physical_path(str(self_auth_parent)),
                                "dev": int(os.stat(self_auth_parent).st_dev),
                                "ino": int(os.stat(self_auth_parent).st_ino),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(options_schema.ConfigError) as own_dep_nest:
                compose_gen.validate_scope(self_own_auth, "selfone", [])
            self.assertEqual(own_dep_nest.exception.code, "MARKER_INSIDE_BIND")

            # Claude R9 P1-1: XFS/F2FS remount fsid drift + Darwin backdated crtime preserve ownership & moved protection.
            if os.geteuid() != 0 and reuse_birth is not None:
                xfs_root = root / "xfs-sim"
                (xfs_root / "a").mkdir(parents=True)
                (xfs_root / "b").mkdir(parents=True)
                xfs_pg = xfs_root / "a" / "pg"
                xfs_priv = xfs_pg / "18" / "docker"
                xfs_priv.mkdir(parents=True)
                xfs_moved = xfs_root / "b" / "pg"
                xfs_a1 = xfs_root / "dep" / "secrets" / "xfsone"
                xfs_a2 = xfs_root / "dep" / "secrets" / "xfstwo"
                xfs_r1 = compose_gen.write_scope(xfs_a1, "xfsone", [{"role": "postgres", "host_path": str(xfs_pg)}])
                xfs_sdoc = json.loads(Path(xfs_r1["scope_path"]).read_text(encoding="utf-8"))
                self.assertIsInstance(xfs_sdoc["binds"][0].get("birth"), int)
                xfs_sdoc["binds"][0]["dev"] = int(xfs_sdoc["binds"][0]["dev"]) + 77
                xfs_sdoc["binds"][0]["st_dev"] = xfs_sdoc["binds"][0]["dev"]
                xfs_sdoc["binds"][0]["fs_id"] = "fsid:0000070000000000"
                Path(xfs_r1["scope_path"]).write_text(json.dumps(xfs_sdoc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                xfs_mp = Path(xfs_r1["markers"][0])
                xfs_mdoc = json.loads(xfs_mp.read_text(encoding="utf-8"))
                self.assertIsInstance(xfs_mdoc.get("birth"), int)
                xfs_mdoc["dev"] = int(xfs_mdoc["dev"]) + 77
                xfs_mdoc["fs_id"] = "fsid:0000070000000000"
                xfs_mp.write_text(json.dumps(xfs_mdoc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                if sys.platform == "darwin":
                    # utime backwards crtime on macOS still validates cleanly at the same path.
                    ut_pg = xfs_root / "utime-pg"
                    ut_priv = ut_pg / "18" / "docker"
                    ut_priv.mkdir(parents=True)
                    ut_auth = xfs_root / "dep" / "secrets" / "utone"
                    compose_gen.write_scope(ut_auth, "utone", [{"role": "postgres", "host_path": str(ut_pg)}])
                    os.utime(ut_pg, (1577836800, 1577836800))
                    ut_priv.chmod(0o111)
                    try:
                        self.assertTrue(
                            compose_gen.validate_scope(ut_auth, "utone", [{"role": "postgres", "host_path": str(ut_pg)}])["valid"]
                        )
                    finally:
                        ut_priv.chmod(0o755)
                xfs_priv.chmod(0o111)
                try:
                    self.assertTrue(compose_gen.validate_scope(xfs_a1, "xfsone", [{"role": "postgres", "host_path": str(xfs_pg)}])["valid"])
                    xfs_pg.rename(xfs_moved)
                    for fb, ec in (
                        ([{"role": "postgres", "host_path": str(xfs_moved)}], "BIND_OWNERSHIP_CONFLICT"),
                        ([{"role": "rustfs", "host_path": str(xfs_root / "b")}], "MARKER_INSIDE_BIND"),
                    ):
                        with self.assertRaises(options_schema.ConfigError) as xfs_err:
                            compose_gen.validate_scope(xfs_a2, "xfstwo", fb)
                        self.assertEqual(xfs_err.exception.code, ec)
                finally:
                    ((xfs_moved if xfs_moved.exists() else xfs_pg) / "18" / "docker").chmod(0o755)

            # Claude R9 P2-1: Module loads and installs cleanly even without ctypes/libffi.
            no_ctypes = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-W",
                    "error",
                    "-c",
                    'import sys; sys.modules["ctypes"] = None; sys.path.insert(0, "scripts"); '
                    'from deploy_local.py import compose_gen; '
                    'res = compose_gen.write_scope(sys.argv[1], "noct", [{"role": "postgres", "host_path": sys.argv[2]}]); '
                    'assert res["written"] is True and compose_gen._get_libc() is None',
                    str(root / "noct-dep" / "secrets" / "noct"),
                    str(root / "noct-pg"),
                ],
                cwd=str(STAGE),
                env=_env(HOME=str(root / "home")),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(no_ctypes.returncode, 0, no_ctypes.stderr)
            if sys.platform == "darwin":
                no_ct_mv = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        "-W",
                        "error",
                        "-c",
                        'import json, pathlib, sys\n'
                        'sys.modules["ctypes"] = None\n'
                        'sys.path.insert(0, "scripts")\n'
                        'from deploy_local.py import compose_gen\n'
                        'root = pathlib.Path(sys.argv[1])\n'
                        'a = root / "a" / "pg"; b = root / "b" / "pg"; b.parent.mkdir(parents=True)\n'
                        'a1 = root / "dep" / "secrets" / "one"; a2 = root / "dep" / "secrets" / "two"\n'
                        'res = compose_gen.write_scope(a1, "one", [{"role": "postgres", "host_path": str(a)}])\n'
                        'assert isinstance(compose_gen._birth_ns(str(a)), int)\n'
                        'sp = pathlib.Path(res["scope_path"]); doc = json.loads(sp.read_text(encoding="utf-8"))\n'
                        'doc["binds"][0]["dev"] += 99; doc["binds"][0]["st_dev"] += 99\n'
                        'sp.write_text(json.dumps(doc), encoding="utf-8")\n'
                        'a.rename(b)\n'
                        'for binds, code in (([{"role": "postgres", "host_path": str(b)}], "BIND_OWNERSHIP_CONFLICT"), ([{"role": "redis", "host_path": str(b / "18" / "docker" / "redis")}], "MARKER_INSIDE_BIND"), ([{"role": "rustfs", "host_path": str(b.parent)}], "MARKER_INSIDE_BIND")):\n'
                        '    try:\n'
                        '        compose_gen.validate_scope(a2, "two", binds)\n'
                        '        raise AssertionError("expected failure")\n'
                        '    except compose_gen.ConfigError as exc:\n'
                        '        assert exc.code == code\n',
                        str(root / "noct-moved"),
                    ],
                    cwd=str(STAGE),
                    env=_env(HOME=str(root / "home")),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(no_ct_mv.returncode, 0, no_ct_mv.stderr)

            # Codex R10 P1-1 & Claude R10 P2-1: Sequential reuse of original path keeps moved generations in retained_binds,
            # and detached disk rerun at same path recognizes reattached disk without false conflict.
            seq_root = root / "seq-reuse"
            (seq_root / "a").mkdir(parents=True)
            (seq_root / "b").mkdir(parents=True)
            (seq_root / "c").mkdir(parents=True)
            seq_a = seq_root / "a" / "pg"
            seq_b = seq_root / "b" / "pg"
            seq_c = seq_root / "c" / "pg"
            seq_a1 = seq_root / "dep" / "secrets" / "one"
            seq_a2 = seq_root / "dep" / "secrets" / "two"
            compose_gen.write_scope(seq_a1, "one", [{"role": "postgres", "host_path": str(seq_a)}])
            seq_a.rename(seq_b)
            compose_gen.write_scope(seq_a1, "one", [{"role": "postgres", "host_path": str(seq_a)}])
            compose_gen.write_scope(seq_a1, "one", [{"role": "rustfs", "host_path": str(seq_root / "store")}])
            seq_a.rename(seq_c)
            compose_gen.write_scope(seq_a1, "one", [{"role": "postgres", "host_path": str(seq_a)}])
            self.assertTrue(compose_gen.validate_scope(seq_a1, "one", [{"role": "postgres", "host_path": str(seq_a)}])["valid"])
            for moved_dir, moved_par in ((seq_b, seq_root / "b"), (seq_c, seq_root / "c")):
                for fb, ec in (
                    ([{"role": "postgres", "host_path": str(moved_dir)}], "BIND_OWNERSHIP_CONFLICT"),
                    ([{"role": "redis", "host_path": str(moved_dir / "18" / "docker" / "redis")}], "MARKER_INSIDE_BIND"),
                    ([{"role": "mega2", "host_path": str(moved_par)}], "MARKER_INSIDE_BIND"),
                ):
                    with self.assertRaises(options_schema.ConfigError) as seq_err:
                        compose_gen.validate_scope(seq_a2, "two", fb)
                    self.assertEqual(seq_err.exception.code, ec)
            self.assertTrue(compose_gen.write_scope(seq_a1, "one", [{"role": "postgres", "host_path": str(seq_b)}])["written"])

            if os.geteuid() != 0:
                re_det = root / "reattach-same"
                re_a = re_det / "pg"
                re_priv = re_a / "18" / "docker"
                re_priv.mkdir(parents=True)
                re_hold = re_det / "detached-disk"
                re_auth = re_det / "dep" / "secrets" / "one"
                compose_gen.write_scope(re_auth, "one", [{"role": "postgres", "host_path": str(re_a)}])
                re_a.rename(re_hold)
                compose_gen.write_scope(re_auth, "one", [{"role": "postgres", "host_path": str(re_a)}])
                re_a.rmdir()
                re_hold.rename(re_a)
                re_priv.chmod(0o111)
                try:
                    self.assertTrue(compose_gen.write_scope(re_auth, "one", [{"role": "postgres", "host_path": str(re_a)}])["written"])
                finally:
                    re_priv.chmod(0o755)

            # Claude R10 P2-2 & Codex R11 P2-1: 64 four-bind rotations reach 256 retained_binds cleanly while keeping moved data protected;
            # run 65 fails closed before directory/marker creation without evicting live data, and unrelated projects remain usable.
            rot_root = root / "rotate-history"
            rot_dep = rot_root / "dep"
            rot_a1 = rot_dep / "secrets" / "one"
            rot_a2 = rot_dep / "secrets" / "two"
            rot_saved_pg = rot_root / "saved" / "pg"
            rot_saved_pg.parent.mkdir(parents=True)
            for r_idx in range(65):
                r_binds = [{"role": role, "host_path": str(rot_root / f"run-{r_idx}" / role)} for role in options_schema.BIND_ROLES]
                self.assertTrue(compose_gen.write_scope(rot_a1, "one", r_binds)["written"])
                if r_idx == 0:
                    (rot_root / "run-0" / "postgres" / "PG_VERSION").write_text("18\n", encoding="utf-8")
                    (rot_root / "run-0" / "postgres").rename(rot_saved_pg)
                    for role in ("redis", "rustfs", "mega2"):
                        (rot_root / "run-0" / role).rmdir()
                    for mf in (rot_root / "run-0").glob(".mega2-owner-*"):
                        mf.unlink()
                    (rot_root / "run-0").rmdir()
                elif r_idx < 64:
                    for role in options_schema.BIND_ROLES:
                        (rot_root / f"run-{r_idx}" / role).rmdir()
                    for mf in (rot_root / f"run-{r_idx}").glob(".mega2-owner-*"):
                        mf.unlink()
                    (rot_root / f"run-{r_idx}").rmdir()
            rot_scope_file = rot_a1 / ".mega2-scope.json"
            rot_scope_before = rot_scope_file.read_text(encoding="utf-8")
            rot_doc = json.loads(rot_scope_before)
            self.assertEqual(len(rot_doc.get("retained_binds", [])), compose_gen.MAX_RETAINED_IDENTITY_BINDS)
            for fb, ec in (
                ([{"role": "postgres", "host_path": str(rot_saved_pg)}], "BIND_OWNERSHIP_CONFLICT"),
                ([{"role": "redis", "host_path": str(rot_saved_pg / "18" / "docker" / "redis")}], "MARKER_INSIDE_BIND"),
                ([{"role": "mega2", "host_path": str(rot_saved_pg.parent)}], "MARKER_INSIDE_BIND"),
            ):
                with self.assertRaises(options_schema.ConfigError) as rot_fb_err:
                    compose_gen.validate_scope(rot_a2, "two", fb)
                self.assertEqual(rot_fb_err.exception.code, ec)

            run65_binds = [{"role": role, "host_path": str(rot_root / "run-65" / role)} for role in options_schema.BIND_ROLES]
            with self.assertRaises(options_schema.ConfigError) as run65_err:
                compose_gen.write_scope(rot_a1, "one", run65_binds)
            self.assertEqual(run65_err.exception.code, "BIND_OWNERSHIP_CONFLICT")
            self.assertFalse((rot_root / "run-65").exists())
            self.assertEqual(rot_scope_file.read_text(encoding="utf-8"), rot_scope_before)

            # Live moved data stays protected and recoverable by owner; unrelated project two stays usable.
            for fb, ec in (
                ([{"role": "postgres", "host_path": str(rot_saved_pg)}], "BIND_OWNERSHIP_CONFLICT"),
                ([{"role": "redis", "host_path": str(rot_saved_pg / "18" / "docker" / "redis")}], "MARKER_INSIDE_BIND"),
                ([{"role": "mega2", "host_path": str(rot_saved_pg.parent)}], "MARKER_INSIDE_BIND"),
            ):
                with self.assertRaises(options_schema.ConfigError) as after65_err:
                    compose_gen.validate_scope(rot_a2, "two", fb)
                self.assertEqual(after65_err.exception.code, ec)
            run64_binds = [{"role": role, "host_path": str(rot_root / "run-64" / role)} for role in options_schema.BIND_ROLES]
            self.assertTrue(compose_gen.write_scope(rot_a1, "one", run64_binds)["written"])
            recover_binds = [{"role": "postgres", "host_path": str(rot_saved_pg)}] + run64_binds[1:]
            self.assertTrue(compose_gen.write_scope(rot_a1, "one", recover_binds)["written"])
            self.assertTrue(compose_gen.validate_scope(rot_a2, "two", [])["valid"])
            self.assertTrue(
                compose_gen.write_scope(rot_a2, "two", [{"role": "postgres", "host_path": str(rot_root / "two-pg")}])["written"]
            )

            cap_hist = rot_dep / "secrets" / "caphist"
            cap_hist.mkdir(parents=True, mode=0o700)
            cap_hist_entries = [
                {
                    "role": "postgres",
                    "realpath": compose_gen._canonical_physical_path(str(rot_root / f"hist-{i}" / "pg")),
                    "dev": 1,
                    "ino": 1000 + i,
                    "birth": 5000 + i,
                    "identity_only": True,
                }
                for i in range(compose_gen.MAX_RETAINED_IDENTITY_BINDS + 10)
            ]
            (cap_hist / ".mega2-scope.json").write_text(
                json.dumps(
                    {
                        "authority_schema": 0,
                        "authority_root": compose_gen._canonical_physical_path(str(cap_hist)),
                        "project": "caphist",
                        "binds": [],
                        "retained_binds": cap_hist_entries,
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(options_schema.ConfigError) as cap_err:
                compose_gen.write_scope(cap_hist, "caphist", [{"role": "redis", "host_path": str(rot_root / "cap-live")}])
            self.assertEqual(cap_err.exception.code, "BIND_OWNERSHIP_CONFLICT")
            self.assertFalse((rot_root / "cap-live").exists())
            # Also verify active retained entries count toward the 256 limit while unrelated projects remain unaffected.
            cap_active_dir = rot_root / "cap-active-0"
            cap_active_dir.mkdir(parents=True)
            cap_act_id = compose_gen._stat_dir_identity(compose_gen._canonical_physical_path(str(cap_active_dir)))
            cap_active_entries = [
                {
                    "role": "postgres",
                    "realpath": compose_gen._canonical_physical_path(str(cap_active_dir)),
                    "dev": cap_act_id[0],
                    "ino": cap_act_id[1],
                }
            ] + cap_hist_entries[: compose_gen.MAX_RETAINED_IDENTITY_BINDS]
            (cap_hist / ".mega2-scope.json").write_text(
                json.dumps(
                    {
                        "authority_schema": 0,
                        "authority_root": compose_gen._canonical_physical_path(str(cap_hist)),
                        "project": "caphist",
                        "binds": [],
                        "retained_binds": cap_active_entries,
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(options_schema.ConfigError) as cap_act_err:
                compose_gen.validate_scope(cap_hist, "caphist", [{"role": "redis", "host_path": str(rot_root / "cap-live-2")}])
            self.assertEqual(cap_act_err.exception.code, "BIND_OWNERSHIP_CONFLICT")
            self.assertTrue(compose_gen.validate_scope(rot_a2, "two", [])["valid"])

            # Codex R10 P1-2: Backdating moved APFS directory via utime still blocks foreign claim on matching vol UUID + ino.
            if sys.platform == "darwin":
                bm_root = root / "backdate-moved"
                (bm_root / "a").mkdir(parents=True)
                (bm_root / "b").mkdir(parents=True)
                bm_old = bm_root / "a" / "pg"
                bm_new = bm_root / "b" / "pg"
                bm_a1 = bm_root / "dep" / "secrets" / "one"
                bm_a2 = bm_root / "dep" / "secrets" / "two"
                compose_gen.write_scope(bm_a1, "one", [{"role": "postgres", "host_path": str(bm_old)}])
                bm_old.rename(bm_new)
                os.utime(bm_new, (1577836800, 1577836800))
                for fb, ec in (
                    ([{"role": "postgres", "host_path": str(bm_new)}], "BIND_OWNERSHIP_CONFLICT"),
                    ([{"role": "redis", "host_path": str(bm_new / "18" / "docker" / "redis")}], "MARKER_INSIDE_BIND"),
                    ([{"role": "rustfs", "host_path": str(bm_root / "b")}], "MARKER_INSIDE_BIND"),
                ):
                    with self.assertRaises(options_schema.ConfigError) as bm_err:
                        compose_gen.write_scope(bm_a2, "two", fb)
                    self.assertEqual(bm_err.exception.code, ec)

            # Codex R10 P1-3 & Claude test gaps: uuid: persistence, no-birth volatile fsid, newer-birth refusal, vol mismatch, identity_only own status, and no-birth reinstall.
            self.assertFalse(
                compose_gen._same_object_fs(
                    1, "vol:11111111-1111-1111-1111-111111111111", 9000, 1, "vol:22222222-2222-2222-2222-222222222222", 9000
                )
            )
            self.assertTrue(
                compose_gen._same_object_fs(1, "uuid:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", None, 99, "uuid:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", None)
            )
            self.assertFalse(
                compose_gen._same_object_fs(1, "uuid:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", None, 1, "uuid:ffffffff-bbbb-cccc-dddd-eeeeeeeeeeee", None)
            )
            self.assertFalse(
                compose_gen._same_object_fs(1, "fsid:0000070000000000", None, 99, "fsid:0000070100000000", None)
            )

            nb_root = root / "no-birth-cases"
            nb_dir = nb_root / "pg"
            nb_priv = nb_dir / "18" / "docker"
            nb_priv.mkdir(parents=True)
            nb_ident = compose_gen._stat_dir_identity(compose_gen._canonical_physical_path(str(nb_dir)))
            nb_auth = nb_root / "dep" / "secrets" / "nbone"
            nb_auth.mkdir(parents=True, mode=0o700)
            (nb_auth / ".mega2-scope.json").write_text(
                json.dumps(
                    {
                        "authority_schema": 0,
                        "authority_root": compose_gen._canonical_physical_path(str(nb_auth)),
                        "project": "nbone",
                        "binds": [
                            {
                                "role": "postgres",
                                "realpath": compose_gen._canonical_physical_path(str(nb_dir)),
                                "dev": nb_ident[0] + 55,
                                "ino": nb_ident[1],
                                "fs_id": "fsid:0000070000000000",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            nb_priv.chmod(0o111)
            try:
                self.assertTrue(compose_gen.validate_scope(nb_auth, "nbone", [{"role": "postgres", "host_path": str(nb_dir)}])["valid"])
                # Newer cand_birth > rec_birth at same path must refuse private subtree (not treated as backdated continuity).
                if nb_ident[3] is not None and os.geteuid() != 0:
                    (nb_auth / ".mega2-scope.json").write_text(
                        json.dumps(
                            {
                                "authority_schema": 0,
                                "authority_root": compose_gen._canonical_physical_path(str(nb_auth)),
                                "project": "nbone",
                                "binds": [
                                    {
                                        "role": "postgres",
                                        "realpath": compose_gen._canonical_physical_path(str(nb_dir)),
                                        "dev": nb_ident[0],
                                        "ino": nb_ident[1],
                                        "birth": max(0, nb_ident[3] - 5_000_000_000),
                                    }
                                ],
                            }
                        ),
                        encoding="utf-8",
                    )
                    with self.assertRaises(options_schema.ConfigError) as newer_err:
                        compose_gen.validate_scope(nb_auth, "nbone", [{"role": "postgres", "host_path": str(nb_dir)}])
                    self.assertEqual(newer_err.exception.code, "BIND_INSPECTION_INCOMPLETE")
            finally:
                nb_priv.chmod(0o755)

            # identity_only record at same path with different inode yields (False, False) in _own_scope_bind_status.
            self.assertEqual(
                compose_gen._own_scope_bind_status(
                    [({"role": "postgres", "dev": nb_ident[0], "ino": nb_ident[1] + 99999, "identity_only": True}, str(nb_dir))],
                    "postgres",
                    compose_gen._canonical_physical_path(str(nb_dir)),
                ),
                (False, False),
            )

            # No-birth reinstall rule both directions: newly created in Phase A allowed; pre-existing blocked.
            reinst_root = root / "no-birth-reinst"
            reinst_gone_pg = compose_gen._canonical_physical_path(str(reinst_root / "gone-pg"))
            reinst_live_rd = reinst_root / "live-rd"
            reinst_live_rd.mkdir(parents=True)
            reinst_live_ident = compose_gen._stat_dir_identity(compose_gen._canonical_physical_path(str(reinst_live_rd)))
            reinst_auth = reinst_root / "dep" / "secrets" / "reinst"
            reinst_auth.mkdir(parents=True, mode=0o700)
            (reinst_auth / ".mega2-scope.json").write_text(
                json.dumps(
                    {
                        "authority_schema": 0,
                        "authority_root": compose_gen._canonical_physical_path(str(reinst_auth)),
                        "project": "reinst",
                        "binds": [
                            {
                                "role": "postgres",
                                "realpath": reinst_gone_pg,
                                "dev": reinst_live_ident[0],
                                "ino": reinst_live_ident[1],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            # Pre-existing live directory NOT created in Phase A fails closed.
            with self.assertRaises(options_schema.ConfigError) as pre_nb_err:
                compose_gen.write_scope(
                    reinst_auth,
                    "reinst",
                    [{"role": "postgres", "host_path": reinst_gone_pg}, {"role": "redis", "host_path": str(reinst_live_rd)}],
                )
            self.assertEqual(pre_nb_err.exception.code, "BIND_OWNERSHIP_CONFLICT")
            reinst_created_in_a = reinst_root / "created-rd"
            # Newly created in Phase A without birth omits target-level conflict while keeping ancestor/moved checks.
            moved_ret = compose_gen._check_recorded_binds(
                [({"role": "postgres", "dev": reinst_live_ident[0], "ino": reinst_live_ident[1]}, reinst_gone_pg)],
                "reinst",
                str(reinst_auth / ".mega2-scope.json"),
                "redis",
                str(reinst_created_in_a),
                (reinst_live_ident[0], reinst_live_ident[1], None, None),
                [],
                cross_role_only=True,
                requested_role_paths={"postgres": compose_gen._compare_path_key(reinst_gone_pg)},
                newly_created_roles={"redis"},
            )
            self.assertIn(reinst_live_ident[1], moved_ret)

            # Round 9 schema metadata type guards (birth, fs_id, identity_only, retained_binds).
            bad_meta_dir = root / "bad-meta-dep" / "secrets" / "badmeta"
            bad_meta_dir.mkdir(parents=True, mode=0o700)
            valid_row = {
                "role": "postgres",
                "realpath": compose_gen._canonical_physical_path(str(root / "bad-meta-pg")),
                "dev": 1,
                "ino": 2,
            }
            for mut_doc in (
                {"authority_schema": 0, "authority_root": str(bad_meta_dir), "project": "badmeta", "binds": [dict(valid_row, birth="bad")]},
                {"authority_schema": 0, "authority_root": str(bad_meta_dir), "project": "badmeta", "binds": [dict(valid_row, birth=True)]},
                {"authority_schema": 0, "authority_root": str(bad_meta_dir), "project": "badmeta", "binds": [dict(valid_row, fs_id=123)]},
                {"authority_schema": 0, "authority_root": str(bad_meta_dir), "project": "badmeta", "binds": [dict(valid_row, fs_id="")]},
                {"authority_schema": 0, "authority_root": str(bad_meta_dir), "project": "badmeta", "binds": [dict(valid_row, identity_only="yes")]},
                {"authority_schema": 0, "authority_root": str(bad_meta_dir), "project": "badmeta", "binds": [], "retained_binds": {}},
            ):
                (bad_meta_dir / ".mega2-scope.json").write_text(json.dumps(mut_doc), encoding="utf-8")
                with self.assertRaises(options_schema.ConfigError) as meta_err:
                    compose_gen.validate_scope(bad_meta_dir, "badmeta", [])
                self.assertEqual(meta_err.exception.code, "BIND_OWNERSHIP_CONFLICT")

            # Valid symlinked user data root works via canonical realpath while symlinked authority fails.
            sym_target = root / "disk2-pg"
            sym_target.mkdir()
            sym_bind = root / "symlink-pg"
            sym_bind.symlink_to(sym_target)
            sym_auth = root / "secrets" / "symok"
            sym_res = compose_gen.write_scope(sym_auth, "symok", [{"role": "postgres", "host_path": str(sym_bind)}])
            self.assertTrue(sym_res["written"])
            self.assertEqual(
                json.loads(Path(sym_res["scope_path"]).read_text(encoding="utf-8"))["binds"][0]["realpath"],
                compose_gen._canonical_physical_path(str(sym_target)),
            )

            evil_auth = root / "evil-link"
            evil_auth.symlink_to(root)
            with self.assertRaises(options_schema.ConfigError) as sym_err:
                compose_gen.write_scope(
                    str(evil_auth / "team2"),
                    "team2",
                    [{"role": "postgres", "host_path": str(root / "unused-pg")}],
                )
            self.assertEqual(sym_err.exception.code, "UNSAFE_PATH")

            # Codex R11 P1-1: Different persistent volume at old path (even with older birth & same inode) still detects A moved away.
            vol_a_id = "vol:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
            vol_b_id = "vol:bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
            vol_root = root / "vol-b-replaces-a"
            vol_orig_pg = vol_root / "data" / "a" / "pg"
            vol_moved_parent = vol_root / "other" / "a"
            vol_moved_pg = vol_moved_parent / "pg"
            vol_moved_pg.mkdir(parents=True)
            vol_orig_pg.mkdir(parents=True)
            orig_stat_fn = compose_gen.os.stat
            orig_fs_id_fn = compose_gen._fs_id
            orig_birth_fn = compose_gen._birth_ns
            vol_orig_real = compose_gen._canonical_physical_path(str(vol_orig_pg))
            vol_moved_real = compose_gen._canonical_physical_path(str(vol_moved_pg))
            vol_shared_ino = int(orig_stat_fn(vol_moved_real).st_ino)
            vol_orig_set = {
                os.path.normcase(os.path.abspath(str(vol_orig_pg))),
                os.path.normcase(os.path.abspath(vol_orig_real)),
            }
            vol_moved_set = {
                os.path.normcase(os.path.abspath(str(vol_moved_pg))),
                os.path.normcase(os.path.abspath(vol_moved_real)),
            }

            def _match_vol_tag(path_arg):
                if isinstance(path_arg, (str, os.PathLike)):
                    pk = os.path.normcase(os.path.abspath(os.fspath(path_arg)))
                    if pk in vol_orig_set:
                        return "orig"
                    if pk in vol_moved_set:
                        return "moved"
                return None

            def _fake_vol_stat(path_arg, *args, **kwargs):
                st_res = orig_stat_fn(path_arg, *args, **kwargs)
                tag = _match_vol_tag(path_arg)
                if tag == "orig":
                    vals = list(st_res)
                    vals[stat.ST_DEV] = 16777248
                    vals[stat.ST_INO] = vol_shared_ino
                    return os.stat_result(vals)
                if tag == "moved":
                    vals = list(st_res)
                    vals[stat.ST_DEV] = 16777244
                    vals[stat.ST_INO] = vol_shared_ino
                    return os.stat_result(vals)
                return st_res

            def _fake_vol_fs_id(path_arg):
                tag = _match_vol_tag(path_arg)
                if tag == "orig":
                    return vol_b_id
                if tag == "moved":
                    return vol_a_id
                return orig_fs_id_fn(path_arg)

            def _fake_vol_birth(path_arg):
                tag = _match_vol_tag(path_arg)
                if tag == "orig":
                    return 1797760182_000000000
                if tag == "moved":
                    return 1797760184_000000000
                return orig_birth_fn(path_arg)

            compose_gen.os.stat = _fake_vol_stat
            compose_gen._fs_id = _fake_vol_fs_id
            compose_gen._birth_ns = _fake_vol_birth
            try:
                self.assertTrue(
                    compose_gen._is_record_moved_away(
                        vol_orig_real,
                        vol_shared_ino,
                        rec_birth=1797760184_000000000,
                        rec_fs_id=vol_a_id,
                    )
                )
                self.assertFalse(
                    compose_gen._same_place(
                        vol_shared_ino,
                        1797760184_000000000,
                        vol_shared_ino,
                        1797760182_000000000,
                        rec_fs_id=vol_a_id,
                        cand_fs_id=vol_b_id,
                    )
                )
                moved_a_scope = vol_root / "dep" / "secrets" / "one"
                moved_a_scope.mkdir(parents=True, mode=0o700)
                rec_a_row = {
                    "role": "postgres",
                    "realpath": vol_orig_real,
                    "dev": 16777248,
                    "ino": vol_shared_ino,
                    "fs_id": vol_a_id,
                    "birth": 1797760184_000000000,
                }
                (moved_a_scope / ".mega2-scope.json").write_text(
                    json.dumps(
                        {
                            "authority_schema": 0,
                            "authority_root": compose_gen._canonical_physical_path(str(moved_a_scope)),
                            "project": "one",
                            "binds": [rec_a_row],
                        }
                    ),
                    encoding="utf-8",
                )
                moved_b_scope = vol_root / "dep" / "secrets" / "two"
                for fb, ec in (
                    ([{"role": "postgres", "host_path": str(vol_moved_pg)}], "BIND_OWNERSHIP_CONFLICT"),
                    ([{"role": "redis", "host_path": str(vol_moved_pg / "18" / "docker" / "redis")}], "MARKER_INSIDE_BIND"),
                    ([{"role": "mega2", "host_path": str(vol_moved_parent)}], "MARKER_INSIDE_BIND"),
                ):
                    with self.assertRaises(options_schema.ConfigError) as vol_err:
                        compose_gen.validate_scope(moved_b_scope, "two", fb)
                    self.assertEqual(vol_err.exception.code, ec)
            finally:
                compose_gen.os.stat = orig_stat_fn
                compose_gen._fs_id = orig_fs_id_fn
                compose_gen._birth_ns = orig_birth_fn

            # Codex R11 P1-2: Darwin native ns vs ctypes=None microsecond transitions, fallback backdating, and precision controls.
            if sys.platform == "darwin":
                self.assertTrue(compose_gen._same_birth(1797760129_871152936, 1797760129_871153000))
                self.assertTrue(compose_gen._same_birth(1797760130_530441000, 1797760130_530441358))
                self.assertFalse(compose_gen._same_birth(1797760130_530441000, 1797760130_530442500))
                self.assertFalse(compose_gen._same_birth(1797760130_530441111, 1797760130_530441222))

                for direction in ("native_to_fallback", "fallback_to_native", "fallback_backdate"):
                    d_root = root / f"darwin-{direction}"
                    d_a = d_root / "a" / "pg"
                    d_b = d_root / "b" / "pg"
                    (d_root / "a").mkdir(parents=True)
                    (d_root / "b").mkdir(parents=True)
                    d_s1 = d_root / "dep" / "secrets" / "one"
                    d_s2 = d_root / "dep" / "secrets" / "two"
                    writer_prelude = "sys.modules['ctypes'] = None; " if direction != "native_to_fallback" else ""
                    reader_prelude = "sys.modules['ctypes'] = None; " if direction != "fallback_to_native" else ""
                    w_sub = subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            "-c",
                            "import sys; "
                            f"{writer_prelude}"
                            f"sys.path.insert(0, {str(STAGE / 'scripts')!r}); "
                            "from deploy_local.py import compose_gen; "
                            f"compose_gen.write_scope({str(d_s1)!r}, 'one', [{{'role': 'postgres', 'host_path': {str(d_a)!r}}}])",
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(w_sub.returncode, 0, w_sub.stderr)
                    d_a.rename(d_b)
                    if direction == "fallback_backdate":
                        os.utime(d_b, (1577836800, 1577836800))
                    nested_target = d_b / "18" / "docker" / "redis"
                    r_sub = subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            "-c",
                            "import sys; "
                            f"{reader_prelude}"
                            f"sys.path.insert(0, {str(STAGE / 'scripts')!r}); "
                            "from deploy_local.py import compose_gen, options_schema; "
                            "reqs = ["
                            f"([{{'role': 'postgres', 'host_path': {str(d_b)!r}}}], 'BIND_OWNERSHIP_CONFLICT'), "
                            f"([{{'role': 'redis', 'host_path': {str(nested_target)!r}}}], 'MARKER_INSIDE_BIND'), "
                            f"([{{'role': 'mega2', 'host_path': {str(d_root / 'b')!r}}}], 'MARKER_INSIDE_BIND'), "
                            "]; "
                            "\nfor binds, code in reqs:\n"
                            "    try:\n"
                            f"        compose_gen.write_scope({str(d_s2)!r}, 'two', binds)\n"
                            "    except options_schema.ConfigError as exc:\n"
                            "        assert exc.code == code, (code, exc.code, str(exc))\n"
                            "    else:\n"
                            "        raise AssertionError(f'expected {code}')\n",
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(r_sub.returncode, 0, r_sub.stderr)
                    self.assertFalse((d_b / "18").exists())
                # Controls under fallback/backdate logic: newer birth & different device must not match moved object.
                self.assertFalse(compose_gen._same_object_fs(100, None, 5000_000000, 100, None, 5000_005000))
                self.assertFalse(compose_gen._same_object_fs(100, None, 5000_000000, 200, None, 4000_000000))

            # Codex R11 P1-3: Sequential reuse of a/pg preserves moved b/pg even without birth (None, fsid:, uuid:).
            for label, fixed_fs_id in (
                ("none", None),
                ("fsid", "fsid:0101010101010101"),
                ("uuid", "uuid:11111111-2222-3333-4444-555555555555"),
            ):
                nb_seq = root / f"no-birth-seq-{label}"
                (nb_seq / "a").mkdir(parents=True)
                (nb_seq / "b").mkdir(parents=True)
                nb_a = nb_seq / "a" / "pg"
                nb_b = nb_seq / "b" / "pg"
                nb_s1 = nb_seq / "dep" / "secrets" / "one"
                nb_s2 = nb_seq / "dep" / "secrets" / "two"
                saved_birth_fn = compose_gen._birth_ns
                saved_fs_fn = compose_gen._fs_id
                compose_gen._birth_ns = lambda _p: None
                compose_gen._fs_id = (lambda _p, val=fixed_fs_id: val)
                try:
                    self.assertTrue(compose_gen.write_scope(nb_s1, "one", [{"role": "postgres", "host_path": str(nb_a)}])["written"])
                    nb_a.rename(nb_b)
                    self.assertTrue(compose_gen.write_scope(nb_s1, "one", [{"role": "postgres", "host_path": str(nb_a)}])["written"])
                    for fb, ec in (
                        ([{"role": "postgres", "host_path": str(nb_b)}], "BIND_OWNERSHIP_CONFLICT"),
                        ([{"role": "redis", "host_path": str(nb_b / "18" / "docker" / "redis")}], "MARKER_INSIDE_BIND"),
                        ([{"role": "mega2", "host_path": str(nb_seq / "b")}], "MARKER_INSIDE_BIND"),
                    ):
                        with self.assertRaises(options_schema.ConfigError) as nbs_err:
                            compose_gen.write_scope(nb_s2, "two", fb)
                        self.assertEqual(nbs_err.exception.code, ec)
                        self.assertFalse((nb_b / "18").exists())
                finally:
                    compose_gen._birth_ns = saved_birth_fn
                    compose_gen._fs_id = saved_fs_fn

            # Claude R11 test gaps: _parse_linux_statfs_id, _linux_block_uuid edge cases, MAX_EVIDENCE_BYTES+1, stale marker without scope.
            self.assertIsNone(compose_gen._parse_linux_statfs_id(0x58465342, 0x11223344, 0x55667788))
            self.assertIsNone(compose_gen._parse_linux_statfs_id(0xF2F52010, 0x11223344, 0x55667788))
            self.assertIsNone(compose_gen._parse_linux_statfs_id(0xEF53, 0, 0))
            self.assertEqual(compose_gen._parse_linux_statfs_id(0xEF53, 0x12345678, 0x9ABCDEF0), "fsid:123456789abcdef0")
            self.assertIsNone(compose_gen._linux_block_uuid(str(root), by_uuid_dir=str(root / "no-such-by-uuid")))
            fake_by_uuid = root / "by-uuid"
            fake_by_uuid.mkdir()
            (fake_by_uuid / ".hidden").write_text("", encoding="utf-8")
            (fake_by_uuid / "dangling").symlink_to(root / "nonexistent-dev")
            (fake_by_uuid / "regular").write_text("", encoding="utf-8")
            self.assertIsNone(compose_gen._linux_block_uuid(str(root), by_uuid_dir=str(fake_by_uuid)))

            big_auth = root / "dep" / "secrets" / "oversize"
            big_auth.mkdir(parents=True, mode=0o700)
            big_scope = big_auth / ".mega2-scope.json"
            big_scope.write_bytes(b" " * (compose_gen.MAX_EVIDENCE_BYTES + 1))
            try:
                with self.assertRaises(options_schema.ConfigError) as big_err:
                    compose_gen.validate_scope(big_auth, "oversize", [])
                self.assertEqual(big_err.exception.code, "BIND_OWNERSHIP_CONFLICT")
            finally:
                big_scope.unlink(missing_ok=True)

            # Stale sibling marker without matching .mega2-scope.json blocks foreign claims, and unowned 0111 subtree fails inspection.
            marker_only_root = root / "marker-only"
            mo_pg = marker_only_root / "pg"
            mo_priv = mo_pg / "18" / "docker"
            mo_priv.mkdir(parents=True)
            mo_s1 = marker_only_root / "dep" / "secrets" / "one"
            mo_s2 = marker_only_root / "dep" / "secrets" / "two"
            compose_gen.write_scope(mo_s1, "one", [{"role": "postgres", "host_path": str(mo_pg)}])
            (mo_s1 / ".mega2-scope.json").unlink()
            with self.assertRaises(options_schema.ConfigError) as mo_foreign_err:
                compose_gen.validate_scope(mo_s2, "two", [{"role": "postgres", "host_path": str(mo_pg)}])
            self.assertEqual(mo_foreign_err.exception.code, "BIND_OWNERSHIP_CONFLICT")
            if os.geteuid() != 0:
                compose_gen.os.unlink(compose_gen.owner_marker_path(compose_gen._canonical_physical_path(str(mo_pg)), "postgres"))
                mo_priv.chmod(0o111)
                try:
                    with self.assertRaises(options_schema.ConfigError) as mo_unowned_err:
                        compose_gen.validate_scope(mo_s2, "two", [{"role": "postgres", "host_path": str(mo_pg)}])
                    self.assertEqual(mo_unowned_err.exception.code, "BIND_INSPECTION_INCOMPLETE")
                finally:
                    mo_priv.chmod(0o755)

            # Codex R12 P1-1: Same-role unchanged path spelling must still block ancestor/descendant self-nesting while keeping normal reruns valid.
            sr_up_root = root / "same-role-move-up"
            sr_up_pg = sr_up_root / "data" / "18" / "docker" / "pg"
            (sr_up_pg / "18" / "docker").mkdir(parents=True)
            (sr_up_pg / "18" / "docker" / "PG_VERSION").write_text("18\n", encoding="utf-8")
            sr_up_s1 = sr_up_root / "dep" / "secrets" / "one"
            compose_gen.write_scope(sr_up_s1, "one", [{"role": "postgres", "host_path": str(sr_up_pg)}])
            sr_up_scope = sr_up_s1 / ".mega2-scope.json"
            sr_up_before = sr_up_scope.read_bytes()
            (sr_up_root / "data").rename(sr_up_root / "hold")
            (sr_up_root / "hold" / "18" / "docker" / "pg").rename(sr_up_root / "data")
            for fn in (compose_gen.validate_scope, compose_gen.write_scope):
                with self.assertRaises(options_schema.ConfigError) as sr_up_err:
                    fn(sr_up_s1, "one", [{"role": "postgres", "host_path": str(sr_up_pg)}])
                self.assertEqual(sr_up_err.exception.code, "MARKER_INSIDE_BIND")
            self.assertEqual(sr_up_scope.read_bytes(), sr_up_before)
            self.assertFalse(sr_up_pg.exists())
            self.assertEqual(list((sr_up_root / "data" / "18" / "docker").glob(".mega2-owner-*")), [])

            sr_dn_root = root / "same-role-move-down"
            sr_dn_pg = sr_dn_root / "a" / "pg"
            (sr_dn_root / "a").mkdir(parents=True)
            sr_dn_s1 = sr_dn_root / "dep" / "secrets" / "one"
            compose_gen.write_scope(sr_dn_s1, "one", [{"role": "postgres", "host_path": str(sr_dn_pg)}])
            sr_dn_scope = sr_dn_s1 / ".mega2-scope.json"
            sr_dn_before = sr_dn_scope.read_bytes()
            sr_dn_pg.rename(sr_dn_root / "tmp_pg")
            sr_dn_pg.mkdir()
            (sr_dn_root / "tmp_pg").rename(sr_dn_pg / "backup")
            for fn in (compose_gen.validate_scope, compose_gen.write_scope):
                with self.assertRaises(options_schema.ConfigError) as sr_dn_err:
                    fn(sr_dn_s1, "one", [{"role": "postgres", "host_path": str(sr_dn_pg)}])
                self.assertEqual(sr_dn_err.exception.code, "MARKER_INSIDE_BIND")
            self.assertEqual(sr_dn_scope.read_bytes(), sr_dn_before)
            self.assertEqual(list(sr_dn_pg.glob(".mega2-owner-*")), [])

            sr_ctrl_root = root / "same-role-ctrl"
            sr_ctrl_pg = sr_ctrl_root / "pg"
            sr_ctrl_s1 = sr_ctrl_root / "dep" / "secrets" / "one"
            compose_gen.write_scope(sr_ctrl_s1, "one", [{"role": "postgres", "host_path": str(sr_ctrl_pg)}])
            self.assertTrue(compose_gen.validate_scope(sr_ctrl_s1, "one", [{"role": "postgres", "host_path": str(sr_ctrl_pg)}])["valid"])
            self.assertTrue(compose_gen.write_scope(sr_ctrl_s1, "one", [{"role": "postgres", "host_path": str(sr_ctrl_pg)}])["written"])

            # Codex R12 P1-2: Darwin ctypes=None obtains real vol: UUID via diskutil and protects backdated + dev-renumbered moves.
            if sys.platform == "darwin":
                native_fs_id = compose_gen._fs_id(str(sr_ctrl_root))
                self.assertIsNotNone(native_fs_id)
                self.assertTrue(native_fs_id.startswith("vol:"))
                d_dev_root = root / "darwin-fallback-dev-renum"
                (d_dev_root / "a").mkdir(parents=True)
                (d_dev_root / "b").mkdir(parents=True)
                d_dev_a = d_dev_root / "a" / "pg"
                d_dev_b = d_dev_root / "b" / "pg"
                d_dev_s1 = d_dev_root / "dep" / "secrets" / "one"
                d_dev_s2 = d_dev_root / "dep" / "secrets" / "two"
                w_dev_sub = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        "-c",
                        "import sys; sys.modules['ctypes'] = None; "
                        f"sys.path.insert(0, {str(STAGE / 'scripts')!r}); "
                        "from deploy_local.py import compose_gen; "
                        f"got_id = compose_gen._fs_id({str(d_dev_root)!r}); "
                        f"assert got_id == {native_fs_id!r}, (got_id, {native_fs_id!r}); "
                        f"compose_gen.write_scope({str(d_dev_s1)!r}, 'one', [{{'role': 'postgres', 'host_path': {str(d_dev_a)!r}}}])",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(w_dev_sub.returncode, 0, w_dev_sub.stderr)
                d_dev_a.rename(d_dev_b)
                os.utime(d_dev_b, (1577836800, 1577836800))
                # Shift recorded dev across both scope and sibling marker to simulate remount device renumbering on same vol: UUID.
                d_scope_json = json.loads((d_dev_s1 / ".mega2-scope.json").read_text(encoding="utf-8"))
                old_dev = d_scope_json["binds"][0]["dev"]
                d_scope_json["binds"][0]["dev"] = old_dev + 12
                d_scope_json["binds"][0]["st_dev"] = old_dev + 12
                (d_dev_s1 / ".mega2-scope.json").write_text(json.dumps(d_scope_json), encoding="utf-8")
                d_nested_target = d_dev_b / "18" / "docker" / "redis"
                r_dev_sub = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        "-c",
                        "import sys; sys.modules['ctypes'] = None; "
                        f"sys.path.insert(0, {str(STAGE / 'scripts')!r}); "
                        "from deploy_local.py import compose_gen, options_schema; "
                        "assert not compose_gen._same_object_fs(16777244, 'vol:11111111-1111-1111-1111-111111111111', 5000, 16777256, 'vol:22222222-2222-2222-2222-222222222222', 4000); "
                        "reqs = ["
                        f"([{{'role': 'postgres', 'host_path': {str(d_dev_b)!r}}}], 'BIND_OWNERSHIP_CONFLICT'), "
                        f"([{{'role': 'redis', 'host_path': {str(d_nested_target)!r}}}], 'MARKER_INSIDE_BIND'), "
                        f"([{{'role': 'mega2', 'host_path': {str(d_dev_root / 'b')!r}}}], 'MARKER_INSIDE_BIND'), "
                        "]; "
                        "\nfor binds, code in reqs:\n"
                        "    try:\n"
                        f"        compose_gen.write_scope({str(d_dev_s2)!r}, 'two', binds)\n"
                        "    except options_schema.ConfigError as exc:\n"
                        "        assert exc.code == code, (code, exc.code, str(exc))\n"
                        "    else:\n"
                        "        raise AssertionError(f'expected {code}')\n",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(r_dev_sub.returncode, 0, r_dev_sub.stderr)
                self.assertFalse((d_dev_b / "18").exists())

            # Codex R12 P2-1: An accepted scope just below MAX_EVIDENCE_BYTES that grows past 8 MiB fails in preflight before directory creation.
            near_auth = root / "dep" / "secrets" / "nearcap"
            near_auth.mkdir(parents=True, mode=0o700)
            near_scope = near_auth / ".mega2-scope.json"
            near_target = root / "nearcap-new-redis"
            try:
                base_doc = {
                    "authority_schema": 0,
                    "authority_root": compose_gen._canonical_physical_path(str(near_auth)),
                    "project": "nearcap",
                    "binds": [
                        {
                            "role": "postgres",
                            "realpath": compose_gen._canonical_physical_path(str(root / "nearcap-absent-pg")),
                            "dev": 1,
                            "ino": 2,
                            "fs_id": "fsid:",
                        }
                    ],
                }
                base_bytes_len = len(json.dumps(base_doc, separators=(",", ":")).encode("utf-8"))
                pad_len = compose_gen.MAX_EVIDENCE_BYTES - base_bytes_len - 32
                base_doc["binds"][0]["fs_id"] = "fsid:" + ("0" * pad_len)
                raw_near = json.dumps(base_doc, separators=(",", ":")).encode("utf-8")
                self.assertLess(len(raw_near), compose_gen.MAX_EVIDENCE_BYTES)
                near_scope.write_bytes(raw_near)
                for fn in (compose_gen.validate_scope, compose_gen.write_scope):
                    with self.assertRaises(options_schema.ConfigError) as near_err:
                        fn(near_auth, "nearcap", [{"role": "redis", "host_path": str(near_target)}])
                    self.assertEqual(near_err.exception.code, "BIND_OWNERSHIP_CONFLICT")
                self.assertFalse(near_target.exists())
                self.assertEqual(near_scope.read_bytes(), raw_near)
            finally:
                near_scope.unlink(missing_ok=True)

            # Claude R13 P2-1 & APFS firmlink cache key: hidden pyexpat still starts & publishes scopes cleanly.
            pyex_root = root / "no-pyexpat"
            pyex_auth = pyex_root / "dep" / "secrets" / "one"
            pyex_pg = pyex_root / "pg"
            pyex_sub = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    "import sys; sys.modules['pyexpat'] = None; "
                    f"sys.path.insert(0, {str(STAGE / 'scripts')!r}); "
                    "from deploy_local.py import compose_gen; "
                    f"res = compose_gen.resolve_scope(cli_project='one', cli_dir={str(pyex_root / 'dep')!r}, home={str(pyex_root)!r}); "
                    f"val = compose_gen.validate_scope({str(pyex_auth)!r}, 'one', [{{'role': 'postgres', 'host_path': {str(pyex_pg)!r}}}]); "
                    f"wr = compose_gen.write_scope({str(pyex_auth)!r}, 'one', [{{'role': 'postgres', 'host_path': {str(pyex_pg)!r}}}]); "
                    "assert res['project'] == 'one' and val['valid'] and wr['written']",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(pyex_sub.returncode, 0, pyex_sub.stderr)
            if sys.platform == "darwin":
                both_off_root = root / "no-ctypes-no-pyexpat"
                both_off_auth = both_off_root / "dep" / "secrets" / "one"
                both_off_pg = both_off_root / "pg"
                both_off_sub = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        "-c",
                        "import sys; sys.modules['ctypes'] = None; sys.modules['pyexpat'] = None; "
                        f"sys.path.insert(0, {str(STAGE / 'scripts')!r}); "
                        "from deploy_local.py import compose_gen; "
                        f"assert compose_gen._fs_id({str(root)!r}) is None; "
                        f"wr = compose_gen.write_scope({str(both_off_auth)!r}, 'one', [{{'role': 'postgres', 'host_path': {str(both_off_pg)!r}}}]); "
                        "assert wr['written']",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(both_off_sub.returncode, 0, both_off_sub.stderr)
                slash_id = compose_gen._darwin_diskutil_vol_uuid("/")
                root_id = compose_gen._darwin_diskutil_vol_uuid(str(root))
                self.assertIsNotNone(slash_id)
                self.assertEqual(root_id, compose_gen._fs_id(str(root)))

            # Codex R13 P1-1: ENAMETOOLONG / NAME_MAX / PATH_MAX preflight checks and short atomic temp prefix.
            def _make_exact_len_dir(base_dir, target_len):
                cur = Path(compose_gen._canonical_physical_path(str(base_dir)))
                while target_len - len(os.fsencode(str(cur))) > 155:
                    cur = cur / ("p" * 150)
                rem = target_len - len(os.fsencode(str(cur))) - 1
                self.assertGreaterEqual(rem, 1)
                self.assertLessEqual(rem, 200)
                cur = cur / ("p" * rem)
                cur.mkdir(parents=True, exist_ok=True)
                self.assertEqual(len(os.fsencode(str(cur))), target_len)
                return cur

            plen_root = root / "path-limits"
            plen_root.mkdir()
            _nmax, _usable_pmax = compose_gen._fs_path_limits(str(plen_root))
            long_leaf_pg = plen_root / ("9" * (_nmax + 5))
            plen_auth = plen_root / "dep" / "secrets" / "one"
            for fn in (compose_gen.validate_scope, compose_gen.write_scope):
                with self.assertRaises(options_schema.ConfigError) as nmax_err:
                    fn(plen_auth, "one", [{"role": "postgres", "host_path": str(long_leaf_pg)}])
                self.assertEqual(nmax_err.exception.code, "BIND_PATH_UNCREATABLE")
            self.assertFalse(os.path.exists(str(long_leaf_pg)))
            self.assertNotIn(long_leaf_pg.name, os.listdir(str(plen_root)))

            sample_marker_name = os.path.basename(compose_gen.owner_marker_path(str(plen_root / "pg"), "postgres"))
            marker_len = len(os.fsencode(sample_marker_name))
            ok_parent_len = _usable_pmax - 1 - marker_len
            ok_parent = _make_exact_len_dir(plen_root / "oklim", ok_parent_len)
            ok_lim_pg = ok_parent / "pg"
            ok_lim_pg.mkdir()
            self.assertTrue(compose_gen.validate_scope(plen_auth, "one", [{"role": "postgres", "host_path": str(ok_lim_pg)}])["valid"])
            ok_wr = compose_gen.write_scope(plen_auth, "one", [{"role": "postgres", "host_path": str(ok_lim_pg)}])
            self.assertTrue(ok_wr["written"])

            bad_parent_len = _usable_pmax - marker_len
            bad_parent = _make_exact_len_dir(plen_root / "badlim", bad_parent_len)
            bad_lim_pg = bad_parent / "pg"
            bad_lim_pg.mkdir()
            plen_bad_auth = plen_root / "dep" / "secrets" / "two"
            for fn in (compose_gen.validate_scope, compose_gen.write_scope):
                with self.assertRaises(options_schema.ConfigError) as mlim_err:
                    fn(plen_bad_auth, "two", [{"role": "postgres", "host_path": str(bad_lim_pg)}])
                self.assertEqual(mlim_err.exception.code, "BIND_PATH_UNCREATABLE")
            self.assertEqual(list(bad_parent.glob(".mega2-owner-*")), [])

            scope_over_len = _usable_pmax - len(os.fsencode(".mega2-scope.json"))
            over_auth = _make_exact_len_dir(plen_root / "overauth", scope_over_len)
            with self.assertRaises(options_schema.ConfigError) as sauth_err:
                compose_gen.validate_scope(over_auth, "three", [])
            self.assertEqual(sauth_err.exception.code, "BIND_PATH_UNCREATABLE")

            # Codex R14 P2-1 & Claude R14 P2-2: Honor APFS/HFS+ char NAME_MAX for multibyte dirs while enforcing Linux byte NAME_MAX.
            mb_root = root / "multibyte-names"
            mb_root.mkdir()
            mb_auth = mb_root / "dep" / "secrets" / "mbproj"
            if sys.platform == "darwin":
                for sub_i, dir_name in enumerate(("汉" * 90, "é" * 140)):
                    ex_dir = mb_root / f"ex{sub_i}" / dir_name
                    ex_dir.mkdir(parents=True)
                    ex_pg = ex_dir / "pg"
                    self.assertTrue(compose_gen.validate_scope(mb_auth, "mbproj", [{"role": "postgres", "host_path": str(ex_pg)}])["valid"])
                miss_zh = mb_root / ("汉" * 90)
                self.assertTrue(compose_gen.validate_scope(mb_auth, "mbproj", [{"role": "postgres", "host_path": str(miss_zh)}])["valid"])
                self.assertTrue(compose_gen.write_scope(mb_auth, "mbproj", [{"role": "postgres", "host_path": str(miss_zh)}])["written"])
                over_zh = mb_root / ("汉" * 260)
                with self.assertRaises(options_schema.ConfigError) as zh_over_err:
                    compose_gen.validate_scope(mb_auth, "mbproj", [{"role": "postgres", "host_path": str(over_zh)}])
                self.assertEqual(zh_over_err.exception.code, "BIND_PATH_UNCREATABLE")
            elif sys.platform.startswith("linux"):
                ok_zh_linux = mb_root / ("汉" * 80)
                self.assertTrue(compose_gen.validate_scope(mb_auth, "mbproj", [{"role": "postgres", "host_path": str(ok_zh_linux)}])["valid"])
                over_zh_linux = mb_root / ("汉" * 90)
                with self.assertRaises(options_schema.ConfigError) as lx_over_err:
                    compose_gen.validate_scope(mb_auth, "mbproj", [{"role": "postgres", "host_path": str(over_zh_linux)}])
                self.assertEqual(lx_over_err.exception.code, "BIND_PATH_UNCREATABLE")

            # Codex R14 P1-1 & Claude R14 P2-1 control: working short symlink chain succeeds while loops/overlong chains fail.
            short_sym_root = root / "short-sym-chain"
            (short_sym_root / "s2").mkdir(parents=True)
            (short_sym_root / "s1").symlink_to("s2")
            (short_sym_root / "s0").symlink_to("s1")
            short_sym_auth = short_sym_root / "dep" / "secrets" / "shortok"
            short_sym_pg = short_sym_root / "s0" / "pg"
            self.assertTrue(compose_gen.validate_scope(short_sym_auth, "shortok", [{"role": "postgres", "host_path": str(short_sym_pg)}])["valid"])
            self.assertTrue(compose_gen.write_scope(short_sym_auth, "shortok", [{"role": "postgres", "host_path": str(short_sym_pg)}])["written"])

            # Codex R15 P1-1: Sibling project authority directories (both named-volume and with scope) cannot be overlapped by binds or markers.
            sib_dep = root / "sib-auth-isolation"
            sib_one = sib_dep / "secrets" / "one"
            sib_two = sib_dep / "secrets" / "two"
            sib_two.mkdir(parents=True, mode=0o700)
            (sib_two / "scope-labels.yml").write_text("services:\n  mega2: {}\n", encoding="utf-8")
            (sib_two / "install.lock").write_text("", encoding="utf-8")
            two_snap = sorted(p.name for p in sib_two.iterdir())
            self.assertTrue(compose_gen.validate_scope(sib_two, "two", [])["valid"])
            for cand_path in (sib_two, sib_two / "cache"):
                for fn in (compose_gen.validate_scope, compose_gen.write_scope):
                    with self.assertRaises(options_schema.ConfigError) as sib_err:
                        fn(sib_one, "one", [{"role": "redis", "host_path": str(cand_path)}])
                    self.assertEqual(sib_err.exception.code, "MARKER_INSIDE_BIND")
            self.assertEqual(sorted(p.name for p in sib_two.iterdir()), two_snap)
            self.assertEqual(list((sib_dep / "secrets").glob(".mega2-owner-*")), [])
            self.assertTrue(compose_gen.validate_scope(sib_two, "two", [])["valid"])

            # Repeat with project two owning an active PostgreSQL scope pointing outside secrets/.
            sib_two_pg = root / "sib-two-pg"
            compose_gen.write_scope(sib_two, "two", [{"role": "postgres", "host_path": str(sib_two_pg)}])
            for cand_path in (sib_two, sib_two / "cache"):
                for fn in (compose_gen.validate_scope, compose_gen.write_scope):
                    with self.assertRaises(options_schema.ConfigError) as sib_scoped_err:
                        fn(sib_one, "one", [{"role": "redis", "host_path": str(cand_path)}])
                    self.assertEqual(sib_scoped_err.exception.code, "MARKER_INSIDE_BIND")
            self.assertEqual(list(sib_two.glob(".mega2-owner-*")), [])
            self.assertTrue(compose_gen.validate_scope(sib_two, "two", [{"role": "postgres", "host_path": str(sib_two_pg)}])["valid"])

            # Codex R15 P1-2: Unit coverage of pending_compose_file equal/enclosing/child/alias rejections.
            pend_root = root / "pending-compose-unit"
            pend_root.mkdir()
            pend_auth = pend_root / "dep" / "secrets" / "one"
            pend_file = pend_root / "dep" / "macos-orbstack-storage-only-compose.yml"
            for bad_bind in (pend_file, pend_file / "pg", pend_root / "dep"):
                with self.assertRaises(options_schema.ConfigError) as pend_err:
                    compose_gen.validate_scope(
                        pend_auth,
                        "one",
                        [{"role": "postgres", "host_path": str(bad_bind)}],
                        pending_compose_file=str(pend_file),
                    )
                self.assertEqual(pend_err.exception.code, "MARKER_INSIDE_BIND")
            disjoint_pg = pend_root / "disjoint-pg"
            self.assertTrue(
                compose_gen.validate_scope(
                    pend_auth,
                    "one",
                    [{"role": "postgres", "host_path": str(disjoint_pg)}],
                    pending_compose_file=str(pend_file),
                )["valid"]
            )

    def test_dl06_apply_stack_preflight_runs_before_wipe_and_preserves_rc2(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            compose_json = root / "compose.json"
            compose_json.write_text(
                json.dumps(
                    {
                        "name": "mega2-macos",
                        "services": {
                            "postgres": {"image": "postgres:18.7-alpine3.24"},
                            "redis": {"image": DEFAULT_PROBE_IMAGE},
                            "rustfs": {"image": "rustfs/rustfs:1.0.7"},
                            "rustfs-init": {"image": "rustfs/rc:v0.1.38"},
                            "mega2": {"image": "genedna/mega2:latest"},
                        },
                        "networks": {"default": {}},
                        "volumes": {
                            "mega2-postgres": {},
                            "mega2-redis": {},
                            "mega2-rustfs": {},
                            "mega2-data": {},
                        },
                    }
                ),
                encoding="utf-8",
            )
            base_yml = root / "macos-orbstack-storage-only-compose.yml"
            base_yml.write_text("name: mega2-macos\nservices:\n  mega2:\n    ports:\n      - '8000:8000'\n", encoding="utf-8")

            state_dir = root / "state"
            state_bad = root / "state-bad"
            auth = state_bad / "secrets" / "wipefail"
            absent_pg = root / "absent-pg"

            # Case 1: invalid scope target (.mega2-scope.json is a directory) rejects BEFORE install.lock, down -v, mkdir pg.
            log_bad_scope = _write_recording_docker(fake_bin, compose_json)
            (auth / ".mega2-scope.json").mkdir(parents=True)
            proc_bad_scope = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=wipefail; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES="$7"; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(state_bad),
                    str(auth),
                    str(base_yml),
                    str(root),
                    str(compose_json),
                    str(absent_pg),
                ],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_bad_scope.returncode, 2, proc_bad_scope.stderr)
            self.assertFalse((auth / "install.lock").exists())
            self.assertFalse(absent_pg.exists())
            self.assertFalse(log_bad_scope.exists())

            # Case 1b: impossible missing bind (<regular-file>/sub) stops BEFORE install.lock, down -v, and mkdir.
            reg_blocker = root / "reg-blocker"
            reg_blocker.write_text("file\n", encoding="utf-8")
            auth_reg = state_dir / "secrets" / "regfail"
            log_reg = _write_recording_docker(fake_bin, compose_json)
            proc_reg = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=regfail; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES="$7"; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(state_dir),
                    str(auth_reg),
                    str(base_yml),
                    str(root),
                    str(compose_json),
                    str(reg_blocker / "sub"),
                ],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_reg.returncode, 2, proc_reg.stderr)
            self.assertFalse((auth_reg / "install.lock").exists())
            self.assertFalse(log_reg.exists())

            # Case 1c & 1d (Codex R13 P1-1): >NAME_MAX missing leaf and >PATH_MAX sibling marker abort BEFORE lock, down -v, mkdir.
            _nmax_ap, _usable_pmax_ap = compose_gen._fs_path_limits(str(root))
            long_leaf_ap = root / ("9" * (_nmax_ap + 5))
            auth_ll = state_dir / "secrets" / "longleaffail"
            log_ll = _write_recording_docker(fake_bin, compose_json)
            proc_ll = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=longleaffail; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES="$7"; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(state_dir),
                    str(auth_ll),
                    str(base_yml),
                    str(root),
                    str(compose_json),
                    str(long_leaf_ap),
                ],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_ll.returncode, 2, proc_ll.stderr)
            self.assertFalse((auth_ll / "install.lock").exists())
            self.assertFalse(os.path.exists(str(long_leaf_ap)))
            self.assertNotIn(long_leaf_ap.name, os.listdir(str(root)))
            self.assertFalse(log_ll.exists())

            marker_bname_len = len(os.fsencode(os.path.basename(compose_gen.owner_marker_path(str(root / "pg"), "postgres"))))
            cur_ap = Path(compose_gen._canonical_physical_path(str(root / "apmarker")))
            target_ap_len = _usable_pmax_ap - marker_bname_len
            while target_ap_len - len(os.fsencode(str(cur_ap))) > 155:
                cur_ap = cur_ap / ("m" * 150)
            rem_ap = target_ap_len - len(os.fsencode(str(cur_ap))) - 1
            cur_ap = cur_ap / ("m" * rem_ap)
            over_marker_pg = cur_ap / "pg"
            over_marker_pg.mkdir(parents=True)
            auth_om = state_dir / "secrets" / "overmarkerfail"
            log_om = _write_recording_docker(fake_bin, compose_json)
            proc_om = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=overmarkerfail; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES="$7"; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(state_dir),
                    str(auth_om),
                    str(base_yml),
                    str(root),
                    str(compose_json),
                    str(over_marker_pg),
                ],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_om.returncode, 2, proc_om.stderr)
            self.assertFalse((auth_om / "install.lock").exists())
            self.assertFalse((auth_om / ".mega2-scope.json").exists())
            self.assertEqual(list(cur_ap.glob(".mega2-owner-*")), [])
            self.assertFalse(log_om.exists())

            # Case 1b2: dangling intermediate symlink (<dangling>/sub) aborts BEFORE install.lock, down -v, and mkdir.
            dangling_link = root / "dangling-blocker"
            dangling_link.symlink_to(root / "absent-link-target")
            auth_dang = state_dir / "secrets" / "dangfail"
            log_dang = _write_recording_docker(fake_bin, compose_json)
            proc_dang = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=dangfail; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES="$7"; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(state_dir),
                    str(auth_dang),
                    str(base_yml),
                    str(root),
                    str(compose_json),
                    str(dangling_link / "sub"),
                ],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_dang.returncode, 2, proc_dang.stderr)
            self.assertIn("UNSAFE_PATH", proc_dang.stderr)
            self.assertFalse((auth_dang / "install.lock").exists())
            self.assertFalse(log_dang.exists())

            # Case 1b3 & 1b4 (Codex R14 P1-1 & Claude R14 P2-1): Cyclic self-symlink & acyclic 60-link chain (ELOOP) abort BEFORE lock, down -v, mkdir.
            self_loop_pg = root / "self-loop-pg"
            self_loop_pg.symlink_to(self_loop_pg.name)
            auth_loop = state_dir / "secrets" / "loopfail"
            log_loop = _write_recording_docker(fake_bin, compose_json)
            proc_loop = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=loopfail; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES="$7"; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(state_dir),
                    str(auth_loop),
                    str(base_yml),
                    str(root),
                    str(compose_json),
                    str(self_loop_pg),
                ],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_loop.returncode, 2, proc_loop.stderr)
            self.assertIn("UNSAFE_PATH", proc_loop.stderr)
            self.assertFalse((auth_loop / "install.lock").exists())
            self.assertFalse(log_loop.exists())

            chain_dir = root / "links"
            chain_dir.mkdir()
            (chain_dir / "l60").mkdir()
            for idx_l in range(59, -1, -1):
                (chain_dir / f"l{idx_l}").symlink_to(f"l{idx_l + 1}")
            chain_pg = chain_dir / "l0" / "pg"
            for fn in (compose_gen.validate_scope, compose_gen.write_scope):
                with self.assertRaises(options_schema.ConfigError) as chain_err:
                    fn(state_dir / "secrets" / "chainunit", "chainunit", [{"role": "postgres", "host_path": str(chain_pg)}])
                self.assertEqual(chain_err.exception.code, "UNSAFE_PATH")
            auth_chain = state_dir / "secrets" / "chainfail"
            log_chain = _write_recording_docker(fake_bin, compose_json)
            proc_chain = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=chainfail; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES="$7"; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(state_dir),
                    str(auth_chain),
                    str(base_yml),
                    str(root),
                    str(compose_json),
                    str(chain_pg),
                ],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_chain.returncode, 2, proc_chain.stderr)
            self.assertIn("UNSAFE_PATH", proc_chain.stderr)
            self.assertFalse((auth_chain / "install.lock").exists())
            self.assertFalse((auth_chain / "scope-labels.yml").exists())
            self.assertFalse((auth_chain / "deploy-local.compose.yml").exists())
            self.assertFalse((chain_dir / "l60" / "pg").exists())
            self.assertFalse(log_chain.exists())

            # Case 1b5 (Codex R14 P2-2): +1 byte over exact authority override/labels boundary aborts BEFORE lock & down -v (valid exact control runs with httpd below).
            ok_proj = "test-project-boundary"
            ok_boundary_pg = root / "ok-boundary-pg"
            ok_boundary_pg.mkdir()
            bad_auth_target_len = _usable_pmax_ap - len(os.fsencode("deploy-local.compose.yml"))
            bad_dep_target_len = bad_auth_target_len - len(os.fsencode(f"/secrets/{ok_proj}"))
            cur_dep_bad = Path(compose_gen._canonical_physical_path(str(root / "badauthwrap")))
            while bad_dep_target_len - len(os.fsencode(str(cur_dep_bad))) > 155:
                cur_dep_bad = cur_dep_bad / ("b" * 150)
            rem_dep_bad = bad_dep_target_len - len(os.fsencode(str(cur_dep_bad))) - 1
            cur_dep_bad = cur_dep_bad / ("b" * rem_dep_bad)
            auth_bad_boundary = cur_dep_bad / "secrets" / ok_proj
            auth_bad_boundary.mkdir(parents=True, mode=0o700)
            log_auth_bad = _write_recording_docker(fake_bin, compose_json)
            proc_auth_bad = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT="$8"; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES="$7"; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(cur_dep_bad),
                    str(auth_bad_boundary),
                    str(base_yml),
                    str(root),
                    str(compose_json),
                    str(ok_boundary_pg),
                    ok_proj,
                ],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_auth_bad.returncode, 2, proc_auth_bad.stderr)
            self.assertIn("BIND_PATH_UNCREATABLE", proc_auth_bad.stderr)
            self.assertEqual(os.listdir(str(auth_bad_boundary)), [])
            self.assertFalse(os.path.exists(str(auth_bad_boundary / "install.lock")))
            self.assertFalse(os.path.exists(str(auth_bad_boundary / "scope-labels.yml")))
            self.assertFalse(os.path.exists(str(auth_bad_boundary / "deploy-local.compose.yml")))
            self.assertFalse(log_auth_bad.exists())

            # Case 1b6 (Codex R15 P1-2 & P2-1): Pending DOWNLOADED_COMPOSE=1 destination colliding with bind or exceeding PATH_MAX aborts BEFORE lock/wipe.
            dl_dep = root / "dl-collide-state"
            dl_auth = dl_dep / "secrets" / "dlfail"
            dl_final = dl_dep / "macos-orbstack-storage-only-compose.yml"
            dl_collide_pg = dl_final / "pg"
            log_dl_col = _write_recording_docker(fake_bin, compose_json)
            proc_dl_col = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=dlfail; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; FINAL_COMPOSE_FILE="$7"; DOWNLOADED_COMPOSE=1; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES="$8"; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(dl_dep),
                    str(dl_auth),
                    str(base_yml),
                    str(root),
                    str(compose_json),
                    str(dl_final),
                    str(dl_collide_pg),
                ],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_dl_col.returncode, 2, proc_dl_col.stderr)
            self.assertIn("MARKER_INSIDE_BIND", proc_dl_col.stderr)
            self.assertFalse((dl_auth / "install.lock").exists())
            self.assertFalse(dl_final.exists())
            self.assertFalse(dl_collide_pg.exists())
            self.assertFalse(log_dl_col.exists())

            url_over_name = ("9" * 90) + ".yml"
            url_over_dep_len = _usable_pmax_ap - len(os.fsencode(url_over_name))
            cur_url_over = Path(compose_gen._canonical_physical_path(str(root / "urloverstate")))
            while url_over_dep_len - len(os.fsencode(str(cur_url_over))) > 155:
                cur_url_over = cur_url_over / ("u" * 150)
            rem_url_over = url_over_dep_len - len(os.fsencode(str(cur_url_over))) - 1
            cur_url_over = cur_url_over / ("u" * rem_url_over)
            cur_url_over.mkdir(parents=True, exist_ok=True)
            url_over_auth = cur_url_over / "secrets" / "urlover"
            url_over_final = cur_url_over / url_over_name
            log_url_over = _write_recording_docker(fake_bin, compose_json)
            proc_url_over = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=urlover; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; FINAL_COMPOSE_FILE="$7"; DOWNLOADED_COMPOSE=1; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(cur_url_over),
                    str(url_over_auth),
                    str(base_yml),
                    str(root),
                    str(compose_json),
                    str(url_over_final),
                ],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_url_over.returncode, 2, proc_url_over.stderr)
            self.assertIn("BIND_PATH_UNCREATABLE", proc_url_over.stderr)
            self.assertFalse(os.path.exists(str(url_over_auth / "install.lock")))
            self.assertEqual(list(cur_url_over.glob(".m2w.*")), [])
            self.assertFalse(log_url_over.exists())

            # Case 1e: absent case-alias conflict (freshpg vs FRESHPG/18/docker/redis) stops BEFORE wipe & mkdir.
            if compose_gen._is_case_insensitive_dir(str(root)):
                auth_case = state_dir / "secrets" / "casewipe"
                log_case = _write_recording_docker(fake_bin, compose_json)
                proc_case = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                        'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=casewipe; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                        'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                        'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                        'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                        'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                        'VOL_DIR_POSTGRES="$7"; VOL_DIR_REDIS="$8"; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                        'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                        "bash",
                        str(SCRIPT),
                        str(state_dir),
                        str(auth_case),
                        str(base_yml),
                        str(root),
                        str(compose_json),
                        str(root / "freshpg"),
                        str(root / "FRESHPG" / "18" / "docker" / "redis"),
                    ],
                    env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(proc_case.returncode, 2, proc_case.stderr)
                self.assertIn("BIND_PATH_OVERLAP", proc_case.stderr)
                self.assertFalse((root / "freshpg").exists())
                self.assertFalse((root / "FRESHPG").exists())
                self.assertFalse((auth_case / "install.lock").exists())
                self.assertFalse(log_case.exists())

            # Case 1c: forbidden label in rendered final.json aborts BEFORE remove_our_gateway or down -v.
            forbidden_compose_json = root / "compose-forbidden.json"
            bad_doc = json.loads(compose_json.read_text(encoding="utf-8"))
            bad_doc["services"]["mega2"]["labels"] = {"com.mega2.deployment_id": "injected"}
            forbidden_compose_json.write_text(json.dumps(bad_doc), encoding="utf-8")
            auth_forb = state_dir / "secrets" / "forbfail"
            log_forb = _write_recording_docker(fake_bin, forbidden_compose_json)
            proc_forb = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=forbfail; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(state_dir),
                    str(auth_forb),
                    str(base_yml),
                    str(root),
                    str(forbidden_compose_json),
                ],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_forb.returncode, 2, proc_forb.stderr)
            self.assertIn("FORBIDDEN_PREMANIFEST_LABEL", proc_forb.stderr)
            recorded_forb = [json.loads(ln) for ln in log_forb.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertFalse(any("down" in cmd for cmd in recorded_forb), recorded_forb)

            # Case 1d: clean input passes dl06_stamp_scope_labels, but forbidden label injected ONLY into final merged render
            # must still fail in apply_stack via dl06_verify_final_labels before down or remove_our_gateway.
            auth_fin = state_dir / "secrets" / "finfail"
            log_fin = _write_recording_docker(
                fake_bin,
                compose_json,
                inject_final_labels={"mega2": {"com.mega2.deployment_id": "late-injected"}},
            )
            proc_fin = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                    'remove_our_gateway() { echo "UNEXPECTED_GW_REMOVAL" >&2; return 99; }; '
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=finfail; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(state_dir),
                    str(auth_fin),
                    str(base_yml),
                    str(root),
                    str(compose_json),
                ],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_fin.returncode, 2, proc_fin.stderr)
            self.assertIn("FORBIDDEN_PREMANIFEST_LABEL", proc_fin.stderr)
            self.assertNotIn("UNEXPECTED_GW_REMOVAL", proc_fin.stderr)
            recorded_fin = [json.loads(ln) for ln in log_fin.read_text(encoding="utf-8").splitlines() if ln.strip()]
            json_renders = [c for c in recorded_fin if c[:1] == ["compose"] and "--format" in c and "json" in c]
            self.assertEqual(len(json_renders), 2, recorded_fin)
            self.assertFalse(any("down" in cmd or "nslookup" in " ".join(cmd) for cmd in recorded_fin), recorded_fin)

            # Case 2: failing Orb DNS probe during VOLUME_ACTION=wipe preserves rc=2 and aborts BEFORE down -v and mkdir pg.
            auth2 = state_dir / "secrets" / "orbwipe"
            log_orb_fail = _write_recording_docker(fake_bin, compose_json, probe_rc=1)
            proc_orb_fail = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=orbwipe; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES="$7"; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(state_dir),
                    str(auth2),
                    str(base_yml),
                    str(root),
                    str(compose_json),
                    str(absent_pg),
                ],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_orb_fail.returncode, 2, proc_orb_fail.stderr)
            self.assertFalse(absent_pg.exists())
            self.assertFalse((auth2 / "deploy-local.compose.yml").exists())
            recorded_fail = [json.loads(ln) for ln in log_orb_fail.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertFalse(any("down" in cmd for cmd in recorded_fail), recorded_fail)
            self.assertTrue(any("nslookup" in " ".join(cmd) for cmd in recorded_fail), recorded_fail)

            # Case 2b: DEPLOY_DIR placed inside existing bind stops apply_stack (named-volume wipe) BEFORE lock & down -v.
            ext_auth = root / "ext-owner" / "secrets" / "extproj"
            ext_pg = root / "ext-pg-bound"
            compose_gen.write_scope(ext_auth, "extproj", [{"role": "postgres", "host_path": str(ext_pg)}])
            nested_dep = ext_pg / "18" / "docker" / "deploy"
            nested_auth = nested_dep / "secrets" / "nested"
            log_nest_auth = _write_recording_docker(fake_bin, compose_json)
            proc_nest_auth = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=nested; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(nested_dep),
                    str(nested_auth),
                    str(base_yml),
                    str(root),
                    str(compose_json),
                ],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_nest_auth.returncode, 2, proc_nest_auth.stderr)
            self.assertIn("MARKER_INSIDE_BIND", proc_nest_auth.stderr)
            self.assertFalse((ext_pg / "18").exists())
            self.assertFalse(log_nest_auth.exists())

            # Case 3: end-to-end apply_stack persists scope-labels.yml, includes it in logs_cmd, surfaces marker warnings, and writes evidence.
            class OkHandler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    body = json.dumps({"paths": {"/api/v1/repos/{repo}/artifacts/": {}}}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, format, *args):
                    return

            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OkHandler)
            srv_port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                auth3 = state_dir / "secrets" / "teamok"
                if os.geteuid() != 0:
                    ro_mount = root / "ro-apply"
                    pg_ok = ro_mount / "pg-ok"
                    pg_ok.mkdir(parents=True)
                    ro_mount.chmod(0o555)
                else:
                    ro_mount = None
                    pg_ok = root / "pg-ok"
                log_ok = _write_recording_docker(fake_bin, compose_json, probe_rc=0)
                tui_log = root / "apply-tui.log"
                try:
                    proc_ok = subprocess.run(
                        [
                            _bash(),
                            "-c",
                            'set -euo pipefail; exec 4>&2; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                            'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=teamok; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                            'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                            'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                            'RECREATE=0; VOLUME_ACTION=create; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                            'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2="$8"; ADMIN_LIST=mega2; '
                            'VOL_DIR_POSTGRES="$7"; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                            'TUI_LOG="$9"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; DOWNLOADED_COMPOSE=0; '
                            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack; printf "LOGS=%s\\n" "$(logs_cmd mega2)"',
                            "bash",
                            str(SCRIPT),
                            str(state_dir),
                            str(auth3),
                            str(base_yml),
                            str(root),
                            str(compose_json),
                            str(pg_ok),
                            str(srv_port),
                            str(tui_log),
                        ],
                        env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                finally:
                    if ro_mount is not None:
                        ro_mount.chmod(0o755)
                ok_auth_target_len = _usable_pmax_ap - 1 - len(os.fsencode("deploy-local.compose.yml"))
                ok_dep_target_len = ok_auth_target_len - len(os.fsencode(f"/secrets/{ok_proj}"))
                cur_dep_ok = Path(compose_gen._canonical_physical_path(str(root / "okauthwrap")))
                while ok_dep_target_len - len(os.fsencode(str(cur_dep_ok))) > 155:
                    cur_dep_ok = cur_dep_ok / ("a" * 150)
                rem_dep_ok = ok_dep_target_len - len(os.fsencode(str(cur_dep_ok))) - 1
                cur_dep_ok = cur_dep_ok / ("a" * rem_dep_ok)
                auth_ok_boundary = cur_dep_ok / "secrets" / ok_proj
                auth_ok_boundary.mkdir(parents=True, mode=0o700)
                log_auth_ok = _write_recording_docker(fake_bin, compose_json, probe_rc=0)
                proc_auth_ok = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                        'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT="$8"; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                        'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                        'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                        'RECREATE=0; VOLUME_ACTION=keep; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                        'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2="$9"; ADMIN_LIST=mega2; '
                        'VOL_DIR_POSTGRES="$7"; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                        'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; DOWNLOADED_COMPOSE=0; '
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                        "bash",
                        str(SCRIPT),
                        str(cur_dep_ok),
                        str(auth_ok_boundary),
                        str(base_yml),
                        str(root),
                        str(compose_json),
                        str(ok_boundary_pg),
                        ok_proj,
                        str(srv_port),
                    ],
                    env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                    text=True,
                    capture_output=True,
                    check=False,
                )
            finally:
                httpd.shutdown()
                httpd.server_close()

            self.assertEqual(proc_auth_ok.returncode, 0, proc_auth_ok.stderr)
            self.assertTrue((auth_ok_boundary / "scope-labels.yml").is_file())
            self.assertTrue((auth_ok_boundary / "deploy-local.compose.yml").is_file())
            self.assertTrue((auth_ok_boundary / ".mega2-scope.json").is_file())
            self.assertTrue(log_auth_ok.exists())

            # Disjoint DOWNLOADED_COMPOSE=1 & exact-boundary valid custom URL controls.
            httpd2 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OkHandler)
            srv2_port = httpd2.server_address[1]
            t2 = threading.Thread(target=httpd2.serve_forever, daemon=True)
            t2.start()
            try:
                dl_ok_dep = root / "dl-ok-state"
                dl_ok_auth = dl_ok_dep / "secrets" / "dlok"
                dl_ok_final = dl_ok_dep / "custom-90-boundary.yml"
                dl_ok_pg = root / "dl-ok-pg"
                log_dl_ok = _write_recording_docker(fake_bin, compose_json, probe_rc=0)
                proc_dl_ok = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                        'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=dlok; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                        'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; FINAL_COMPOSE_FILE="$8"; DOWNLOADED_COMPOSE=1; '
                        'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=storage; ACCESS=local; '
                        'RECREATE=0; VOLUME_ACTION=keep; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                        'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2="$9"; ADMIN_LIST=mega2; '
                        'VOL_DIR_POSTGRES="$7"; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                        'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; '
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                        "bash",
                        str(SCRIPT),
                        str(dl_ok_dep),
                        str(dl_ok_auth),
                        str(base_yml),
                        str(root),
                        str(compose_json),
                        str(dl_ok_pg),
                        str(dl_ok_final),
                        str(srv2_port),
                    ],
                    env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                    text=True,
                    capture_output=True,
                    check=False,
                )
            finally:
                httpd2.shutdown()
                httpd2.server_close()
            self.assertEqual(proc_dl_ok.returncode, 0, proc_dl_ok.stderr)
            self.assertTrue(dl_ok_final.is_file())
            self.assertTrue((dl_ok_auth / ".mega2-scope.json").is_file())
            self.assertEqual(list(dl_ok_dep.glob(".m2w.*")), [])
            self.assertTrue(log_dl_ok.exists())

            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertTrue((auth3 / "scope-labels.yml").is_file())
            self.assertEqual(stat.S_IMODE((auth3 / "scope-labels.yml").stat().st_mode), 0o600)
            self.assertTrue((auth3 / ".mega2-scope.json").is_file())
            self.assertIn("deploy-local.compose.yml", proc_ok.stdout)
            rendered_compose = auth3 / "deploy-local.compose.yml"
            self.assertTrue(rendered_compose.is_file())
            self.assertEqual(stat.S_IMODE(rendered_compose.stat().st_mode), 0o600)
            rendered_doc = json.loads(rendered_compose.read_text(encoding="utf-8"))
            expected_root = compose_gen._canonical_physical_path(str(auth3))
            for section in ("services", "volumes", "networks"):
                entries = rendered_doc.get(section) or {}
                self.assertTrue(entries, section)
                for name, spec in entries.items():
                    labels = compose_gen._labels_as_dict((spec or {}).get("labels"))
                    self.assertEqual(labels.get("com.mega2.project"), "teamok", f"{section}.{name}")
                    self.assertEqual(labels.get("com.mega2.authority_root"), expected_root, f"{section}.{name}")
            if os.geteuid() != 0:
                install_logs = sorted((state_dir / "logs").glob("deploy-local-*.log"))
                self.assertTrue(
                    any("bind_parent is not writable" in p.read_text(encoding="utf-8") for p in install_logs),
                    install_logs,
                )
                self.assertIn("bind_parent is not writable", proc_ok.stderr)
            calls = [json.loads(ln) for ln in log_ok.read_text(encoding="utf-8").splitlines() if ln.strip()]
            probe_idx = next(i for i, c in enumerate(calls) if c[:1] == ["run"] and "nslookup" in " ".join(c))
            up_idx = next(i for i, c in enumerate(calls) if c[:1] == ["compose"] and "up" in c)
            self.assertLess(probe_idx, up_idx)

            # Direct ENAMETOOLONG regression check for manifest precheck/load/compose-override on >= PATH_MAX paths.
            cur_mf = Path(compose_gen._canonical_physical_path(str(root / "mf-pmax")))
            mf_dir_target = (_usable_pmax_ap + 2) - len(os.fsencode(manifest.MANIFEST_NAME)) - 1
            while mf_dir_target - len(os.fsencode(str(cur_mf))) > 155:
                cur_mf = cur_mf / ("m" * 150)
            rem_mf = mf_dir_target - len(os.fsencode(str(cur_mf))) - 1
            auth_long_mf = cur_mf / ("m" * max(1, rem_mf))
            auth_long_mf.mkdir(parents=True, mode=0o700)
            mf_long_path = manifest.manifest_path(auth_long_mf)
            self.assertGreaterEqual(len(os.fsencode(str(mf_long_path))), _usable_pmax_ap + 1)
            self.assertIsNone(manifest.load_manifest(mf_long_path))
            self.assertEqual(
                manifest.precheck_write_entry(str(auth_long_mf), ok_proj, "deploy"),
                {"allowed": True, "state": None},
            )
            with contextlib.redirect_stdout(io.StringIO()) as ov_out:
                ov_rc = manifest.cli(["compose-override", "--authority-root", str(auth_long_mf), "--project", ok_proj])
            self.assertEqual(ov_rc, 3)
            self.assertIn(manifest.AUTHORITY_COMPOSE_NAME, ov_out.getvalue())
            mf_doc = manifest.new_manifest(
                manifest.new_deployment_id(),
                ok_proj,
                str(auth_long_mf),
                challenge_state="fenced",
            )
            dfd_mf = os.open(str(auth_long_mf), os.O_RDONLY | os.O_DIRECTORY)
            try:
                mfd = os.open(manifest.MANIFEST_NAME, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600, dir_fd=dfd_mf)
                try:
                    os.write(mfd, (json.dumps(mf_doc, sort_keys=True) + "\n").encode("utf-8"))
                finally:
                    os.close(mfd)
            finally:
                os.close(dfd_mf)
            loaded_long = manifest.load_manifest(mf_long_path)
            self.assertIsNotNone(loaded_long)
            self.assertEqual(loaded_long["challenge_state"], "fenced")
            with self.assertRaises(manifest.AuthorityError) as long_err:
                manifest.precheck_write_entry(str(auth_long_mf), ok_proj, "deploy")
            self.assertEqual(long_err.exception.code, "AUTHORITY_STATE_BLOCKED")
            with contextlib.redirect_stdout(io.StringIO()) as pre_out:
                pre_rc = manifest.cli(["precheck-write", "--authority-root", str(auth_long_mf), "--project", ok_proj, "--op", "deploy"])
            self.assertEqual(pre_rc, 3)
            self.assertEqual(json.loads(pre_out.getvalue())["error"]["code"], "AUTHORITY_STATE_BLOCKED")

    def test_dl06_root_compose_files_unchanged(self):
        def digest(name):
            return hashlib.sha256((STAGE / name).read_bytes()).hexdigest()

        before = {name: digest(name) for name in ROOT_COMPOSE_NAMES}
        with self.assertRaises(options_schema.ConfigError) as caught:
            compose_gen.write_generated(STAGE / "linux-megaui-compose.yml", "changed: true\n", repo_root=STAGE)
        self.assertEqual(caught.exception.code, "ROOT_COMPOSE_IMMUTABLE")
        with self.assertRaises(options_schema.ConfigError) as direct:
            compose_gen.write_generated(STAGE / "linux-megaui-compose.yml", "changed: true\n")
        self.assertEqual(direct.exception.code, "ROOT_COMPOSE_IMMUTABLE")
        with self.assertRaises(options_schema.ConfigError) as nested:
            compose_gen.write_generated(STAGE / "scripts" / "dl06-generated.yml", "x: 1\n")
        self.assertEqual(nested.exception.code, "ROOT_COMPOSE_IMMUTABLE")
        self.assertFalse((STAGE / "scripts" / "dl06-generated.yml").exists())
        with tempfile.TemporaryDirectory() as tmp:
            out = compose_gen.write_generated(Path(tmp) / "ok.yml", "services: {}\n")
            self.assertTrue(out.is_file())
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        after = {name: digest(name) for name in ROOT_COMPOSE_NAMES}
        self.assertEqual(before, after)

    def test_dl06_orb_dns_probe_plan_and_shell_contract(self):
        long_proj = "p" + "0123456789" * 6 + "ab"
        self.assertEqual(len(long_proj), 63)
        plan = compose_gen.plan_orb_dns_probe(long_proj, phase="first-install", target_container_exists=False)
        self.assertEqual(plan["method"], "temporary-probe-container")
        self.assertEqual(plan["probe"]["depends_on"], [])
        self.assertIsNone(plan["target_container"])
        self.assertEqual(plan["target_hostname"], f"{long_proj}-rustfs.orb.local")
        self.assertFalse(plan["blocks_on_missing_target"])
        self.assertFalse(plan["depends_on_target"])
        self.assertEqual(plan["probe"]["image"], DEFAULT_PROBE_IMAGE)
        self.assertEqual(plan["probe"]["pull_policy"], "missing")
        self.assertLessEqual(len(plan["probe"]["container_name"]), 63)
        self.assertEqual(plan["hostname"], f"{plan['probe']['container_name']}.orb.local")
        self.assertEqual(plan["probe"]["entrypoint"], "/bin/sh")
        self.assertEqual(plan["probe"]["command"][0], "-c")
        self.assertIn('nslookup "$1"', plan["probe"]["command"][1])
        self.assertIn("-lt 3", plan["probe"]["command"][1])
        self.assertEqual(plan["probe"]["command"][2:], ["_", plan["hostname"]])
        self.assertNotEqual(plan["probe"]["container_name"], f"{long_proj}-rustfs")
        self.assertNotEqual(plan["hostname"], plan["target_hostname"])
        self.assertTrue(plan["probe"]["remove"])

        ready = compose_gen.plan_orb_dns_probe("team", phase="rustfs-ready", target_container_exists=True)
        self.assertEqual(ready["method"], "after-rustfs-ready")
        self.assertTrue(ready["depends_on_target"])
        self.assertEqual(ready["target_container"], "team-rustfs")
        self.assertEqual(ready["hostname"], "team-rustfs.orb.local")
        self.assertIsNone(ready["probe"])

        with self.assertRaises(options_schema.ConfigError):
            compose_gen.plan_orb_dns_probe("team", phase="unknown-phase")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            stub_fail = root / "docker"
            stub_fail.write_text("#!/usr/bin/env bash\necho 'daemon err' >&2\nexit 1\n", encoding="utf-8")
            stub_fail.chmod(0o755)
            proc = subprocess.run(
                [_bash(), "-c", 'source "$1"; dl06_orb_dns_probe', "bash", str(SCRIPT)],
                env=_env(
                    HOME=str(root),
                    TMPDIR=str(tmp_work),
                    PATH=str(root) + os.pathsep + os.environ["PATH"],
                    PLATFORM="macos",
                    PROJECT=long_proj,
                    DEPLOY_PULL_POLICY="never",
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout)
            err_doc = json.loads(proc.stderr)["error"]
            self.assertEqual(err_doc["code"], "ORB_DNS_PROBE_FAILED")
            self.assertIn("daemon err", err_doc["message"])

            ok_dir = root / "ok"
            ok_dir.mkdir()
            log = root / "args.txt"
            (ok_dir / "docker").write_text(
                "#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> \"$PROBE_ARGS_LOG\"\nexit 0\n",
                encoding="utf-8",
            )
            (ok_dir / "docker").chmod(0o755)
            passed = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'source "$1"; dl06_orb_dns_probe; printf "NAME=%s\\n" "$DL06_LAST_PROBE_NAME"',
                    "bash",
                    str(SCRIPT),
                ],
                env=_env(
                    HOME=str(root),
                    TMPDIR=str(tmp_work),
                    PATH=str(ok_dir) + os.pathsep + os.environ["PATH"],
                    PLATFORM="macos",
                    PROJECT=long_proj,
                    DEPLOY_PULL_POLICY="never",
                    PROBE_ARGS_LOG=str(log),
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(passed.returncode, 0, passed.stderr)
            probe_line = next(ln for ln in passed.stdout.splitlines() if ln.startswith("NAME="))
            probe_name = probe_line.split("=", 1)[1]
            self.assertLessEqual(len(probe_name), 63)
            args = log.read_text(encoding="utf-8")
            self.assertIn("--pull never", args)
            self.assertIn(DEFAULT_PROBE_IMAGE, args)
            self.assertIn(f"{probe_name}.orb.local", args)
            self.assertNotIn("rustfs.orb.local", args)

            nobin = root / "nobin"
            nobin.mkdir()
            # Loading the bundled authority wrappers requires sed. Only Docker
            # availability should differ between the two probe environments.
            for directory in (nobin, ok_dir):
                (directory / "sed").symlink_to("/usr/bin/sed")
            absent = subprocess.run(
                [_bash(), "-c", 'source "$1"; dl06_orb_dns_probe', "bash", str(SCRIPT)],
                env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(nobin), PLATFORM="macos", PROJECT="team"),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(absent.returncode, 2)
            self.assertEqual(json.loads(absent.stderr)["error"]["code"], "ORB_DNS_PROBE_FAILED")

            for proj in ("BadProj", "team.alpha"):
                bad_p = subprocess.run(
                    [_bash(), "-c", 'source "$1"; dl06_orb_dns_probe', "bash", str(SCRIPT)],
                    env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(ok_dir), PLATFORM="macos", PROJECT=proj),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(bad_p.returncode, 2)
                self.assertEqual(json.loads(bad_p.stderr)["error"]["code"], "INVALID_VALUE")

            for env_noop in (
                _env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(nobin), PLATFORM="linux", PROJECT="team"),
                _env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(nobin), PLATFORM="macos", PROJECT="team", RECREATE="1"),
            ):
                noop = subprocess.run(
                    [_bash(), "-c", 'source "$1"; dl06_orb_dns_probe', "bash", str(SCRIPT)],
                    env=env_noop,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(noop.returncode, 0, noop.stderr)

    def test_dl06_scope_and_marker_performance_under_80ms(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority = os.path.join(tmp, "secrets", "perfproj")
            binds = [
                {"role": role, "host_path": os.path.join(tmp, "binds", role)}
                for role in options_schema.BIND_ROLES
            ]
            t0 = time.perf_counter()
            resolved = compose_gen.resolve_scope(
                cli_project="perfproj",
                cli_dir=tmp,
                home=tmp,
            )
            model = compose_gen.base_model(resolved["project"], resolved["authority_root"], "megaui")
            _ = compose_gen.emit_model(model)
            cpu_elapsed_ms = (time.perf_counter() - t0) * 1000.0
            result = compose_gen.write_scope(resolved["authority_root"], resolved["project"], binds)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertTrue(result["written"])
            self.assertLess(cpu_elapsed_ms, 80.0)
            # `write_scope` performs 5 atomic `fsync` writes and walks ancestor directories
            # (including shared host `/tmp`) for foreign ownership markers; under loaded
            # self-hosted CI runners (with concurrent Docker test dependencies), relax the
            # wall-clock I/O budget while preserving the strict `< 80ms` local budget.
            in_ci = (
                os.environ.get("CI", "").strip().lower() in ("1", "true", "yes")
                or os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true"
            )
            if in_ci:
                raw_budget = os.environ.get("MEGA2_DL06_PERF_BUDGET_MS", "").strip()
                if raw_budget:
                    budget_ms = float(raw_budget)
                    self.assertTrue(
                        math.isfinite(budget_ms) and budget_ms > 0.0,
                        f"invalid MEGA2_DL06_PERF_BUDGET_MS={raw_budget!r}",
                    )
                else:
                    budget_ms = 2000.0
            else:
                budget_ms = 80.0
            self.assertLess(elapsed_ms, budget_ms)

    def test_dl06_round17_case_secrets_and_cross_deploy_dir_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            base_yml = root / "linux-storage-only-compose.yml"
            base_yml.write_text("name: mega2-linux\nservices:\n  mega2:\n    ports:\n      - '8000:8000'\n", encoding="utf-8")
            compose_json = root / "compose.json"
            compose_json.write_text(
                json.dumps(
                    {
                        "name": "mega2-linux",
                        "services": {
                            "postgres": {"image": "postgres:18.7-alpine3.24"},
                            "redis": {"image": DEFAULT_PROBE_IMAGE},
                            "rustfs": {"image": "rustfs/rustfs:1.0.7"},
                            "rustfs-init": {"image": "rustfs/rc:v0.1.38"},
                            "mega2": {"image": "genedna/mega2:latest"},
                        },
                        "networks": {"default": {}},
                        "volumes": {
                            "mega2-postgres": {},
                            "mega2-redis": {},
                            "mega2-rustfs": {},
                            "mega2-data": {},
                        },
                    }
                ),
                encoding="utf-8",
            )

            class OkHandler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    body = json.dumps({"paths": {"/api/v1/repos/{repo}/artifacts/": {}}}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, format, *args):
                    return

            def run_apply(dep_dir, auth_dir, proj_name, srv_port, vol_action="create", pg_dir="", rd_dir=""):
                return subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                        'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT="$8"; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                        'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                        'cp "$6" "$TMP_DIR/config.json"; PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; '
                        'RECREATE=0; VOLUME_ACTION="$9"; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                        'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2="$7"; ADMIN_LIST=mega2; '
                        'VOL_DIR_POSTGRES="${10}"; VOL_DIR_REDIS="${11}"; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                        'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; DOWNLOADED_COMPOSE=0; '
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                        "bash",
                        str(SCRIPT),
                        str(dep_dir),
                        str(auth_dir),
                        str(base_yml),
                        str(root),
                        str(compose_json),
                        str(srv_port),
                        proj_name,
                        vol_action,
                        str(pg_dir) if pg_dir else "",
                        str(rd_dir) if rd_dir else "",
                    ],
                    env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                    text=True,
                    capture_output=True,
                    check=False,
                )

            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OkHandler)
            srv_port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                # 1. Cross-MEGA2_DEPLOY_DIR private authority isolation (runs on both macOS and Linux).
                dep_a = root / "dep-a"
                dep_b = root / "dep-b"
                auth_a_x = dep_a / "secrets" / "x"
                auth_b_two = dep_b / "secrets" / "two"
                auth_b_three = dep_b / "secrets" / "three"
                three_pg = root / "dep-b-three-pg"
                _write_recording_docker(fake_bin, compose_json, probe_rc=0)
                res_two = run_apply(dep_b, auth_b_two, "two", srv_port, vol_action="create")
                self.assertEqual(res_two.returncode, 0, res_two.stderr)
                self.assertFalse((auth_b_two / ".mega2-scope.json").exists())
                self.assertTrue((auth_b_two / "scope-labels.yml").is_file())
                res_three = run_apply(dep_b, auth_b_three, "three", srv_port, vol_action="create", pg_dir=three_pg)
                self.assertEqual(res_three.returncode, 0, res_three.stderr)
                self.assertTrue((auth_b_three / ".mega2-scope.json").is_file())

                before_two = sorted(p.name for p in auth_b_two.iterdir())
                for bad_cross_bind in (
                    auth_b_two,
                    auth_b_two / "cache",
                    auth_b_three / "cache",
                    dep_b / "secrets" / "newsub",
                    dep_b / "secrets",
                    dep_b,
                ):
                    with self.assertRaises(options_schema.ConfigError) as err_val:
                        compose_gen.validate_scope(auth_a_x, "x", [{"role": "redis", "host_path": str(bad_cross_bind)}])
                    self.assertEqual(err_val.exception.code, "MARKER_INSIDE_BIND", str(bad_cross_bind))
                    with self.assertRaises(options_schema.ConfigError) as err_wr:
                        compose_gen.write_scope(auth_a_x, "x", [{"role": "redis", "host_path": str(bad_cross_bind)}])
                    self.assertEqual(err_wr.exception.code, "MARKER_INSIDE_BIND", str(bad_cross_bind))
                    log_x = _write_recording_docker(fake_bin, compose_json, probe_rc=0)
                    res_x = run_apply(dep_a, auth_a_x, "x", srv_port, vol_action="wipe", rd_dir=bad_cross_bind)
                    self.assertEqual(res_x.returncode, 2, f"{bad_cross_bind}: {res_x.stderr}")
                    self.assertIn("MARKER_INSIDE_BIND", res_x.stderr)
                    self.assertFalse(log_x.exists(), str(bad_cross_bind))

                # Foreign deploy_dir nested inside depB/secrets/two is also refused.
                nested_foreign_auth = auth_b_two / "nested-dep" / "secrets" / "nestx"
                with self.assertRaises(options_schema.ConfigError) as err_nest:
                    compose_gen.validate_scope(nested_foreign_auth, "nestx", [])
                self.assertEqual(err_nest.exception.code, "MARKER_INSIDE_BIND")

                self.assertEqual(sorted(p.name for p in auth_b_two.iterdir()), before_two)
                res_two_rerun = run_apply(dep_b, auth_b_two, "two", srv_port, vol_action="create")
                self.assertEqual(res_two_rerun.returncode, 0, res_two_rerun.stderr)

                # Unrelated non-mega2 directory named secrets/redis-cache remains usable.
                unrelated_bind = root / "other-app" / "secrets" / "redis-cache"
                unrelated_res = compose_gen.write_scope(
                    auth_a_x, "x", [{"role": "redis", "host_path": str(unrelated_bind)}]
                )
                self.assertTrue(unrelated_res["written"])

                # 2. Case-insensitive APFS vs case-sensitive filesystem behavior for dep/Secrets vs dep/secrets.
                if compose_gen._is_case_insensitive_dir(str(root)):
                    # Case A: Pre-existing dep/Secrets before named-volume project 'two'.
                    pre_dep = root / "pre-case-dep"
                    (pre_dep / "Secrets").mkdir(parents=True, mode=0o700)
                    res_pre_two = run_apply(pre_dep, pre_dep / "secrets" / "two", "two", srv_port, vol_action="create")
                    self.assertEqual(res_pre_two.returncode, 0, res_pre_two.stderr)
                    pre_one_auth = pre_dep / "secrets" / "one"
                    for pre_bad in (
                        pre_dep / "secrets" / "two",
                        pre_dep / "Secrets" / "two",
                        pre_dep / "secrets" / "two" / "cache",
                        pre_dep / "secrets",
                        pre_dep / "Secrets",
                        pre_dep,
                    ):
                        with self.assertRaises(options_schema.ConfigError) as pre_err:
                            compose_gen.write_scope(pre_one_auth, "one", [{"role": "redis", "host_path": str(pre_bad)}])
                        self.assertEqual(pre_err.exception.code, "MARKER_INSIDE_BIND", str(pre_bad))
                        log_pre = _write_recording_docker(fake_bin, compose_json, probe_rc=0)
                        proc_pre = run_apply(pre_dep, pre_one_auth, "one", srv_port, vol_action="wipe", rd_dir=pre_bad)
                        self.assertEqual(proc_pre.returncode, 2, f"{pre_bad}: {proc_pre.stderr}")
                        self.assertFalse(log_pre.exists(), str(pre_bad))
                        self.assertFalse(os.path.exists(str(pre_one_auth / "install.lock")))

                    # Case B: Rename secrets -> Secrets after named-volume 'two' and moved-PG 'pgtwo' runs.
                    ren_dep = root / "ren-case-dep"
                    ren_a_pg = root / "ren-move" / "a" / "pg"
                    ren_b_parent = root / "ren-move" / "b"
                    res_ren_two = run_apply(ren_dep, ren_dep / "secrets" / "two", "two", srv_port, vol_action="create")
                    self.assertEqual(res_ren_two.returncode, 0, res_ren_two.stderr)
                    res_ren_pg = run_apply(ren_dep, ren_dep / "secrets" / "pgtwo", "pgtwo", srv_port, vol_action="create", pg_dir=ren_a_pg)
                    self.assertEqual(res_ren_pg.returncode, 0, res_ren_pg.stderr)
                    (ren_a_pg / "PG_VERSION").write_text("18\n", encoding="utf-8")
                    ren_b_parent.mkdir(parents=True)
                    os.rename(str(ren_a_pg), str(ren_b_parent / "pg"))
                    os.rename(str(ren_dep / "secrets"), str(ren_dep / "Secrets"))

                    ren_b_pg = ren_b_parent / "pg"
                    ren_one_auth = ren_dep / "secrets" / "one"
                    for ren_bad in (
                        ren_dep / "secrets" / "two",
                        ren_dep / "secrets" / "two" / "cache",
                        ren_b_pg,
                        ren_b_pg / "18" / "docker" / "redis",
                        ren_b_parent,
                    ):
                        with self.assertRaises(options_schema.ConfigError) as ren_val_err:
                            compose_gen.validate_scope(ren_one_auth, "one", [{"role": "redis", "host_path": str(ren_bad)}])
                        self.assertIn(ren_val_err.exception.code, ("MARKER_INSIDE_BIND", "BIND_OWNERSHIP_CONFLICT"), str(ren_bad))
                        log_ren = _write_recording_docker(fake_bin, compose_json, probe_rc=0)
                        proc_ren = run_apply(ren_dep, ren_one_auth, "one", srv_port, vol_action="wipe", rd_dir=ren_bad)
                        self.assertEqual(proc_ren.returncode, 2, f"{ren_bad}: {proc_ren.stderr}")
                        self.assertFalse(log_ren.exists(), str(ren_bad))
                        self.assertFalse(os.path.exists(str(ren_b_parent / ".mega2-owner-redis.json")))
                        self.assertFalse(os.path.exists(str(ren_b_pg / "18" / "docker" / ".mega2-owner-redis.json")))

                    # Owning projects still validate and rerun cleanly after secrets -> Secrets rename.
                    self.assertTrue(compose_gen.validate_scope(ren_dep / "secrets" / "two", "two", [])["valid"])
                    self.assertTrue(
                        compose_gen.validate_scope(
                            ren_dep / "secrets" / "pgtwo",
                            "pgtwo",
                            [{"role": "postgres", "host_path": str(ren_b_pg)}],
                        )["valid"]
                    )
                    res_ren_two_again = run_apply(ren_dep, ren_dep / "secrets" / "two", "two", srv_port, vol_action="create")
                    self.assertEqual(res_ren_two_again.returncode, 0, res_ren_two_again.stderr)

                    # Cross-deploy-dir APFS Secrets/ variants also remain blocked.
                    os.rename(str(dep_b / "secrets"), str(dep_b / "Secrets"))
                    for cross_case_bad in (
                        dep_b / "Secrets" / "two",
                        dep_b / "Secrets" / "two" / "cache",
                        dep_b / "Secrets" / "newsub",
                        dep_b / "Secrets",
                        dep_b / "secrets" / "two",
                    ):
                        with self.assertRaises(options_schema.ConfigError) as cross_case_err:
                            compose_gen.validate_scope(auth_a_x, "x", [{"role": "redis", "host_path": str(cross_case_bad)}])
                        self.assertEqual(cross_case_err.exception.code, "MARKER_INSIDE_BIND", str(cross_case_bad))
                else:
                    # Case-sensitive Linux: dep/Secrets is genuinely distinct from dep/secrets and is not treated as mega2 Secrets root when devoid of evidence,
                    # whereas dep_b/secrets/two IS still isolated across deploy dirs (tested above).
                    cs_dep = root / "cs-dep"
                    cs_cap_sec = cs_dep / "Secrets" / "other"
                    cs_cap_sec.mkdir(parents=True)
                    cs_res = compose_gen.write_scope(
                        cs_dep / "secrets" / "one",
                        "one",
                        [{"role": "redis", "host_path": str(cs_cap_sec / "cache")}],
                    )
                    self.assertTrue(cs_res["written"])
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_dl06_round18_case_marker_enclosure_and_secrets_neighbors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            base_yml = root / "linux-storage-only-compose.yml"
            base_yml.write_text("name: mega2-linux\nservices:\n  mega2:\n    ports:\n      - '8000:8000'\n", encoding="utf-8")
            compose_json = root / "compose.json"
            compose_json.write_text(
                json.dumps(
                    {
                        "name": "mega2-linux",
                        "services": {
                            "postgres": {"image": "postgres:18.7-alpine3.24"},
                            "redis": {"image": DEFAULT_PROBE_IMAGE},
                            "rustfs": {"image": "rustfs/rustfs:1.0.7"},
                            "rustfs-init": {"image": "rustfs/rc:v0.1.38"},
                            "mega2": {"image": "genedna/mega2:latest"},
                        },
                        "networks": {"default": {}},
                        "volumes": {
                            "mega2-postgres": {},
                            "mega2-redis": {},
                            "mega2-rustfs": {},
                            "mega2-data": {},
                        },
                    }
                ),
                encoding="utf-8",
            )

            class OkHandler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    body = json.dumps({"paths": {"/api/v1/repos/{repo}/artifacts/": {}}}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, format, *args):
                    return

            def run_apply(dep_dir, auth_dir, proj_name, srv_port, vol_action="create", pg_dir="", rd_dir="", rf_dir=""):
                return subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                        'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT="$8"; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                        'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                        'cp "$6" "$TMP_DIR/config.json"; PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; '
                        'RECREATE=0; VOLUME_ACTION="$9"; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                        'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2="$7"; ADMIN_LIST=mega2; '
                        'VOL_DIR_POSTGRES="${10}"; VOL_DIR_REDIS="${11}"; VOL_DIR_RUSTFS="${12}"; VOL_DIR_MEGA2=""; '
                        'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; DOWNLOADED_COMPOSE=0; '
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                        "bash",
                        str(SCRIPT),
                        str(dep_dir),
                        str(auth_dir),
                        str(base_yml),
                        str(root),
                        str(compose_json),
                        str(srv_port),
                        proj_name,
                        vol_action,
                        str(pg_dir) if pg_dir else "",
                        str(rd_dir) if rd_dir else "",
                        str(rf_dir) if rf_dir else "",
                    ],
                    env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                    text=True,
                    capture_output=True,
                    check=False,
                )

            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OkHandler)
            srv_port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                _write_recording_docker(fake_bin, compose_json, probe_rc=0)
                dep_a = root / "dep-a"
                auth_a_x = dep_a / "secrets" / "x"

                if compose_gen._is_case_insensitive_dir(str(root)):
                    # Codex R17 P1-1: .json -> .JSON owner marker suffix change on APFS after same-parent bind rename.
                    dep_b_ren = root / "dep-b-ren"
                    ren_data = root / "ren-data"
                    pg_orig = ren_data / "pg"
                    res_pg = run_apply(dep_b_ren, dep_b_ren / "secrets" / "two", "two", srv_port, vol_action="create", pg_dir=pg_orig)
                    self.assertEqual(res_pg.returncode, 0, res_pg.stderr)
                    (pg_orig / "18" / "docker").mkdir(parents=True)
                    (pg_orig / "18" / "docker" / "PG_VERSION").write_text("18\n", encoding="utf-8")

                    pg_moved = ren_data / "renamed"
                    os.rename(str(pg_orig), str(pg_moved))
                    markers = [p for p in ren_data.iterdir() if p.name.startswith(".mega2-owner-postgres-")]
                    self.assertEqual(len(markers), 1, markers)
                    marker_upper = markers[0].with_name(markers[0].stem + ".JSON")
                    os.rename(str(markers[0]), str(marker_upper))
                    self.assertTrue(os.path.exists(str(markers[0])))

                    for bad_ren in (pg_moved, pg_moved / "18" / "docker" / "redis"):
                        with self.assertRaises(options_schema.ConfigError) as ren_val_err:
                            compose_gen.validate_scope(auth_a_x, "x", [{"role": "redis", "host_path": str(bad_ren)}])
                        self.assertIn(ren_val_err.exception.code, ("BIND_OWNERSHIP_CONFLICT", "MARKER_INSIDE_BIND"), str(bad_ren))
                        with self.assertRaises(options_schema.ConfigError) as ren_wr_err:
                            compose_gen.write_scope(auth_a_x, "x", [{"role": "redis", "host_path": str(bad_ren)}])
                        self.assertIn(ren_wr_err.exception.code, ("BIND_OWNERSHIP_CONFLICT", "MARKER_INSIDE_BIND"), str(bad_ren))
                        log_ren = _write_recording_docker(fake_bin, compose_json, probe_rc=0)
                        proc_ren = run_apply(dep_a, auth_a_x, "x", srv_port, vol_action="wipe", rd_dir=bad_ren)
                        self.assertEqual(proc_ren.returncode, 2, f"{bad_ren}: {proc_ren.stderr}")
                        self.assertFalse(log_ren.exists(), str(bad_ren))
                        self.assertEqual(
                            sorted(p.name for p in (pg_moved / "18" / "docker").iterdir()),
                            ["PG_VERSION"],
                            str(bad_ren),
                        )

                    # Codex R17 P2-1 Case A: Isolated named-only fixture with uppercased evidence filenames.
                    dep_named = root / "dep-named-ci"
                    auth_named = dep_named / "secrets" / "two"
                    res_named = run_apply(dep_named, auth_named, "two", srv_port, vol_action="create")
                    self.assertEqual(res_named.returncode, 0, res_named.stderr)
                    self.assertFalse((auth_named / ".mega2-scope.json").exists())
                    for fn in ("scope-labels.yml", "install.lock", "deploy-local.compose.yml"):
                        src_ev = auth_named / fn
                        self.assertTrue(src_ev.is_file(), fn)
                        os.rename(str(src_ev), str(auth_named / fn.upper()))
                    for enc_bad in (dep_named, dep_named / "secrets"):
                        with self.assertRaises(options_schema.ConfigError) as enc_err:
                            compose_gen.validate_scope(auth_a_x, "x", [{"role": "redis", "host_path": str(enc_bad)}])
                        self.assertEqual(enc_err.exception.code, "MARKER_INSIDE_BIND", str(enc_bad))
                        log_enc = _write_recording_docker(fake_bin, compose_json, probe_rc=0)
                        proc_enc = run_apply(dep_a, auth_a_x, "x", srv_port, vol_action="wipe", rd_dir=enc_bad)
                        self.assertEqual(proc_enc.returncode, 2, f"{enc_bad}: {proc_enc.stderr}")
                        self.assertIn("MARKER_INSIDE_BIND", proc_enc.stderr)
                        self.assertFalse(log_enc.exists())
                        self.assertFalse(any(p.name.startswith(".mega2-owner-") for p in enc_bad.parent.iterdir()))
                    self.assertEqual(run_apply(dep_named, auth_named, "two", srv_port, vol_action="create").returncode, 0)

                    # Also with Secrets directory variant.
                    os.rename(str(dep_named / "secrets"), str(dep_named / "Secrets"))
                    for fn in ("scope-labels.yml", "install.lock", "deploy-local.compose.yml"):
                        src_ev = auth_named / fn
                        if src_ev.is_file():
                            os.rename(str(src_ev), str(auth_named / fn.upper()))
                    for enc_bad in (dep_named, dep_named / "Secrets"):
                        with self.assertRaises(options_schema.ConfigError) as enc_s_err:
                            compose_gen.validate_scope(auth_a_x, "x", [{"role": "redis", "host_path": str(enc_bad)}])
                        self.assertEqual(enc_s_err.exception.code, "MARKER_INSIDE_BIND", str(enc_bad))
                    self.assertTrue(compose_gen.validate_scope(auth_named, "two", [])["valid"])

                    # Codex R17 P2-1 Case B: Isolated bind-only fixture with uppercased .mega2-scope.json & .JSON marker (unmoved PG).
                    dep_scoped = root / "dep-scoped-ci"
                    auth_scoped = dep_scoped / "secrets" / "three"
                    sc_data = root / "scoped-data"
                    pg_three = sc_data / "pg3"
                    res_sc = run_apply(dep_scoped, auth_scoped, "three", srv_port, vol_action="create", pg_dir=pg_three)
                    self.assertEqual(res_sc.returncode, 0, res_sc.stderr)
                    for fn in (".mega2-scope.json", "scope-labels.yml", "install.lock", "deploy-local.compose.yml"):
                        src_ev = auth_scoped / fn
                        self.assertTrue(src_ev.is_file(), fn)
                        os.rename(str(src_ev), str(auth_scoped / fn.upper()))
                    sc_markers = [p for p in sc_data.iterdir() if p.name.startswith(".mega2-owner-postgres-")]
                    self.assertEqual(len(sc_markers), 1, sc_markers)
                    os.rename(str(sc_markers[0]), str(sc_markers[0].with_name(sc_markers[0].stem + ".JSON")))

                    for sc_bad in (dep_scoped, dep_scoped / "secrets", sc_data):
                        with self.assertRaises(options_schema.ConfigError) as sc_err:
                            compose_gen.validate_scope(auth_a_x, "x", [{"role": "redis", "host_path": str(sc_bad)}])
                        self.assertEqual(sc_err.exception.code, "MARKER_INSIDE_BIND", str(sc_bad))
                        log_sc = _write_recording_docker(fake_bin, compose_json, probe_rc=0)
                        proc_sc = run_apply(dep_a, auth_a_x, "x", srv_port, vol_action="wipe", rd_dir=sc_bad)
                        self.assertEqual(proc_sc.returncode, 2, f"{sc_bad}: {proc_sc.stderr}")
                        self.assertFalse(log_sc.exists())
                    self.assertEqual(
                        run_apply(dep_scoped, auth_scoped, "three", srv_port, vol_action="create", pg_dir=pg_three).returncode,
                        0,
                    )
                else:
                    # Case-sensitive Linux control: uppercase marker/evidence filenames are unrelated files on disk.
                    cs_parent = root / "cs-case-parent"
                    cs_parent.mkdir(parents=True)
                    (cs_parent / ".mega2-owner-postgres-deadbeef0000.JSON").write_text("{}", encoding="utf-8")
                    cs_bind = cs_parent / "pg"
                    cs_app = root / "cs-app" / "secrets" / "two"
                    cs_app.mkdir(parents=True, mode=0o700)
                    (cs_app / "SCOPE-LABELS.YML").write_text("x: 1\n", encoding="utf-8")
                    self.assertTrue(
                        compose_gen.write_scope(
                            root / "cs-dep" / "secrets" / "one",
                            "one",
                            [{"role": "redis", "host_path": str(cs_bind)}, {"role": "postgres", "host_path": str(root / "cs-app")}],
                        )["written"]
                    )

                # Claude R17 P2-1: Working installs near unrelated secrets/ neighbours, 0311 parent, otherapp/install.lock, & RustFS object dir.
                shared_sec = root / "shared-env" / "secrets"
                shared_sec.mkdir(parents=True)
                locked_nb = shared_sec / "locked-nb"
                locked_nb.mkdir()
                other_app = shared_sec / "otherapp"
                other_app.mkdir()
                (other_app / "install.lock").write_text("external-lock\n", encoding="utf-8")

                try:
                    if os.geteuid() != 0:
                        locked_nb.chmod(0o000)

                    # Deployment under shared/secrets/mydeploy (default named-volume).
                    my_dep = shared_sec / "mydeploy"
                    res_mydep = run_apply(my_dep, my_dep / "secrets" / "myproj", "myproj", srv_port, vol_action="create")
                    self.assertEqual(res_mydep.returncode, 0, res_mydep.stderr)

                    # Data folders shared/secrets/pg and shared/secrets/pg/data under external deploy dir.
                    ext_dep = root / "ext-shared-dep"
                    ext_auth = ext_dep / "secrets" / "extshared"
                    pg_child = shared_sec / "pg"
                    res_ext1 = run_apply(ext_dep, ext_auth, "extshared", srv_port, vol_action="create", pg_dir=pg_child)
                    self.assertEqual(res_ext1.returncode, 0, res_ext1.stderr)
                    ext_dep2 = root / "ext-shared-dep2"
                    res_ext2 = run_apply(
                        ext_dep2,
                        ext_dep2 / "secrets" / "extshared2",
                        "extshared2",
                        srv_port,
                        vol_action="create",
                        pg_dir=shared_sec / "pgsub" / "data",
                    )
                    self.assertEqual(res_ext2.returncode, 0, res_ext2.stderr)

                    if os.geteuid() != 0:
                        shared_sec.chmod(0o311)
                        my_dep311 = shared_sec / "mydeploy311"
                        res_311_dep = run_apply(
                            my_dep311,
                            my_dep311 / "secrets" / "p311",
                            "p311",
                            srv_port,
                            vol_action="create",
                        )
                        self.assertEqual(res_311_dep.returncode, 0, res_311_dep.stderr)
                        ext_dep3 = root / "ext-shared-dep3"
                        res_311_pg = run_apply(
                            ext_dep3,
                            ext_dep3 / "secrets" / "ext311",
                            "ext311",
                            srv_port,
                            vol_action="create",
                            pg_dir=shared_sec / "pg311" / "data",
                        )
                        self.assertEqual(res_311_pg.returncode, 0, res_311_pg.stderr)
                finally:
                    if os.path.exists(str(shared_sec)):
                        shared_sec.chmod(0o755)
                    if os.path.exists(str(locked_nb)):
                        locked_nb.chmod(0o755)

                # Under mode 0311 on a real mega2 secrets/ dir, targeting dep-b/secrets/two/cache STILL fails via ancestor check.
                real_nv_dep = root / "real-nv-dep"
                real_nv_auth = real_nv_dep / "secrets" / "two"
                self.assertEqual(run_apply(real_nv_dep, real_nv_auth, "two", srv_port, vol_action="create").returncode, 0)
                if os.geteuid() != 0:
                    (real_nv_dep / "secrets").chmod(0o311)
                try:
                    with self.assertRaises(options_schema.ConfigError) as anc_311_err:
                        compose_gen.validate_scope(auth_a_x, "x", [{"role": "redis", "host_path": str(real_nv_auth / "cache")}])
                    self.assertEqual(anc_311_err.exception.code, "MARKER_INSIDE_BIND")
                finally:
                    (real_nv_dep / "secrets").chmod(0o700)

                # RustFS object-store directory named secrets/web/install.lock/ (containing xl.meta) must not break reruns.
                rfs_dep = root / "rfs-dep"
                rfs_auth = rfs_dep / "secrets" / "rfsapp"
                rfs_bind = root / "rfs-data"
                self.assertEqual(run_apply(rfs_dep, rfs_auth, "rfsapp", srv_port, vol_action="create", rf_dir=rfs_bind).returncode, 0)
                obj_dir = rfs_bind / "bucket" / "secrets" / "web" / "install.lock"
                obj_dir.mkdir(parents=True)
                (obj_dir / "xl.meta").write_text("obj\n", encoding="utf-8")
                self.assertTrue(compose_gen.validate_scope(rfs_auth, "rfsapp", [{"role": "rustfs", "host_path": str(rfs_bind)}])["valid"])
                self.assertTrue(compose_gen.write_scope(rfs_auth, "rfsapp", [{"role": "rustfs", "host_path": str(rfs_bind)}])["written"])
                self.assertEqual(run_apply(rfs_dep, rfs_auth, "rfsapp", srv_port, vol_action="create", rf_dir=rfs_bind).returncode, 0)
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_dl06_round19_unicode_aliases_and_rustfs_json_object_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            base_yml = root / "linux-storage-only-compose.yml"
            base_yml.write_text("name: mega2-linux\nservices:\n  mega2:\n    ports:\n      - '8000:8000'\n", encoding="utf-8")
            compose_json = root / "compose.json"
            compose_json.write_text(
                json.dumps(
                    {
                        "name": "mega2-linux",
                        "services": {
                            "postgres": {"image": "postgres:18.7-alpine3.24"},
                            "redis": {"image": DEFAULT_PROBE_IMAGE},
                            "rustfs": {"image": "rustfs/rustfs:1.0.7"},
                            "rustfs-init": {"image": "rustfs/rc:v0.1.38"},
                            "mega2": {"image": "genedna/mega2:latest"},
                        },
                        "networks": {"default": {}},
                        "volumes": {
                            "mega2-postgres": {},
                            "mega2-redis": {},
                            "mega2-rustfs": {},
                            "mega2-data": {},
                        },
                    }
                ),
                encoding="utf-8",
            )

            class OkHandler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    body = json.dumps({"paths": {"/api/v1/repos/{repo}/artifacts/": {}}}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, format, *args):
                    return

            def run_apply(dep_dir, auth_dir, proj_name, srv_port, vol_action="create", pg_dir="", rd_dir="", rf_dir=""):
                return subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; ' + _SCOPE_RUNTIME +
                        'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT="$8"; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                        'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                        'cp "$6" "$TMP_DIR/config.json"; PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; '
                        'RECREATE=0; VOLUME_ACTION="$9"; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                        'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2="$7"; ADMIN_LIST=mega2; '
                        'VOL_DIR_POSTGRES="${10}"; VOL_DIR_REDIS="${11}"; VOL_DIR_RUSTFS="${12}"; VOL_DIR_MEGA2=""; '
                        'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; DOWNLOADED_COMPOSE=0; '
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack',
                        "bash",
                        str(SCRIPT),
                        str(dep_dir),
                        str(auth_dir),
                        str(base_yml),
                        str(root),
                        str(compose_json),
                        str(srv_port),
                        proj_name,
                        vol_action,
                        str(pg_dir) if pg_dir else "",
                        str(rd_dir) if rd_dir else "",
                        str(rf_dir) if rf_dir else "",
                    ],
                    env=_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                    text=True,
                    capture_output=True,
                    check=False,
                )

            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OkHandler)
            srv_port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                _write_recording_docker(fake_bin, compose_json, probe_rc=0)
                dep_a = root / "dep-a"
                auth_a_x = dep_a / "secrets" / "x"

                if compose_gen._is_case_insensitive_dir(str(root)):
                    # Codex R18 P1-1: Unicode-equivalent marker suffix (.j<U+017F>on) after same-parent rename on APFS.
                    dep_b_u = root / "dep-b-longs"
                    u_data = root / "longs-data"
                    pg_orig = u_data / "pg"
                    self.assertEqual(
                        run_apply(dep_b_u, dep_b_u / "secrets" / "two", "two", srv_port, vol_action="create", pg_dir=pg_orig).returncode,
                        0,
                    )
                    (pg_orig / "18" / "docker").mkdir(parents=True)
                    (pg_orig / "18" / "docker" / "PG_VERSION").write_text("18\n", encoding="utf-8")
                    pg_moved = u_data / "renamed"
                    os.rename(str(pg_orig), str(pg_moved))
                    markers = [p for p in u_data.iterdir() if p.name.startswith(".mega2-owner-postgres-")]
                    self.assertEqual(len(markers), 1, markers)
                    marker_longs = markers[0].with_name(markers[0].stem + ".j\u017fon")
                    os.rename(str(markers[0]), str(marker_longs))
                    if os.path.exists(str(markers[0])) and os.path.samefile(str(markers[0]), str(marker_longs)):
                        for bad_u in (pg_moved, pg_moved / "18" / "docker" / "redis", u_data):
                            with self.assertRaises(options_schema.ConfigError) as u_val_err:
                                compose_gen.validate_scope(auth_a_x, "x", [{"role": "redis", "host_path": str(bad_u)}])
                            self.assertIn(u_val_err.exception.code, ("BIND_OWNERSHIP_CONFLICT", "MARKER_INSIDE_BIND"), str(bad_u))
                            with self.assertRaises(options_schema.ConfigError) as u_wr_err:
                                compose_gen.write_scope(auth_a_x, "x", [{"role": "redis", "host_path": str(bad_u)}])
                            self.assertIn(u_wr_err.exception.code, ("BIND_OWNERSHIP_CONFLICT", "MARKER_INSIDE_BIND"), str(bad_u))
                            log_u = _write_recording_docker(fake_bin, compose_json, probe_rc=0)
                            proc_u = run_apply(dep_a, auth_a_x, "x", srv_port, vol_action="wipe", rd_dir=bad_u)
                            self.assertEqual(proc_u.returncode, 2, f"{bad_u}: {proc_u.stderr}")
                            self.assertFalse(log_u.exists(), str(bad_u))
                            self.assertEqual(
                                sorted(p.name for p in (pg_moved / "18" / "docker").iterdir()),
                                ["PG_VERSION"],
                                str(bad_u),
                            )

                    # Codex R18 P2-1: Unicode-equivalent secrets dir (<U+017F>ecrets) across deployments on APFS.
                    dep_sec_u = root / "dep-sec-longs"
                    auth_sec_u = dep_sec_u / "secrets" / "two"
                    self.assertEqual(run_apply(dep_sec_u, auth_sec_u, "two", srv_port, vol_action="create").returncode, 0)
                    longs_sec = dep_sec_u / "\u017fecrets"
                    os.rename(str(dep_sec_u / "secrets"), str(longs_sec))
                    if os.path.exists(str(dep_sec_u / "secrets")) and os.path.samefile(str(dep_sec_u / "secrets"), str(longs_sec)):
                        for bad_sec_u in (
                            longs_sec / "two",
                            longs_sec / "two" / "cache",
                            longs_sec / "newsub",
                            longs_sec,
                            dep_sec_u,
                        ):
                            with self.assertRaises(options_schema.ConfigError) as sec_u_err:
                                compose_gen.validate_scope(auth_a_x, "x", [{"role": "redis", "host_path": str(bad_sec_u)}])
                            self.assertEqual(sec_u_err.exception.code, "MARKER_INSIDE_BIND", str(bad_sec_u))
                            log_su = _write_recording_docker(fake_bin, compose_json, probe_rc=0)
                            proc_su = run_apply(dep_a, auth_a_x, "x", srv_port, vol_action="wipe", rd_dir=bad_sec_u)
                            self.assertEqual(proc_su.returncode, 2, f"{bad_sec_u}: {proc_su.stderr}")
                            self.assertFalse(log_su.exists(), str(bad_sec_u))
                        self.assertEqual(run_apply(dep_sec_u, auth_sec_u, "two", srv_port, vol_action="create").returncode, 0)
                else:
                    # Case-sensitive Linux control: U+017F marker and secrets directory remain distinct files/dirs.
                    cs_parent = root / "cs-longs-parent"
                    cs_parent.mkdir(parents=True)
                    (cs_parent / ".mega2-owner-postgres-deadbeef0000.j\u017fon").write_text("{}", encoding="utf-8")
                    cs_sec = root / "cs-longs-app" / "\u017fecrets" / "other"
                    cs_sec.mkdir(parents=True)
                    (cs_sec / "scope-labels.yml").write_text("x: 1\n", encoding="utf-8")
                    self.assertTrue(
                        compose_gen.write_scope(
                            root / "cs-longs-dep" / "secrets" / "one",
                            "one",
                            [
                                {"role": "redis", "host_path": str(cs_parent / "pg")},
                                {"role": "postgres", "host_path": str(root / "cs-longs-app")},
                            ],
                        )["written"]
                    )

                # Codex R18 P2-2 & Claude Code R18 P2-1: RustFS object directories for ALL evidence names (including JSON names).
                rfs_dep = root / "rfs-json-dep"
                rfs_auth = rfs_dep / "secrets" / "rfsjson"
                rfs_bind = root / "rfs-json-data"
                self.assertEqual(run_apply(rfs_dep, rfs_auth, "rfsjson", srv_port, vol_action="create", rf_dir=rfs_bind).returncode, 0)
                for obj_rel in (
                    "bucket/web/.mega2-scope.json",
                    "bucket/web-upper/.MEGA2-SCOPE.JSON",
                    "bucket/web/.mega2-owner-archive.json",
                    "bucket/web/.mega2-owner-postgres-deadbeef0000.json",
                    "bucket/secrets/web/install.lock",
                    "bucket/secrets/web/scope-labels.yml",
                    "bucket/secrets/web/deploy-local.compose.yml",
                ):
                    od = rfs_bind / obj_rel
                    od.mkdir(parents=True)
                    (od / "xl.meta").write_text("obj\n", encoding="utf-8")
                self.assertTrue(compose_gen.validate_scope(rfs_auth, "rfsjson", [{"role": "rustfs", "host_path": str(rfs_bind)}])["valid"])
                self.assertTrue(compose_gen.write_scope(rfs_auth, "rfsjson", [{"role": "rustfs", "host_path": str(rfs_bind)}])["written"])
                self.assertEqual(run_apply(rfs_dep, rfs_auth, "rfsjson", srv_port, vol_action="create", rf_dir=rfs_bind).returncode, 0)

                # Real marker nested inside an object directory must still be caught during traversal.
                nested_real_dir = rfs_bind / "bucket" / "web" / ".mega2-scope.json" / "nested"
                nested_real_dir.mkdir(parents=True)
                nested_real_file = nested_real_dir / ".mega2-scope.json"
                nested_real_file.write_text("{}", encoding="utf-8")
                with self.assertRaises(options_schema.ConfigError) as nest_real_err:
                    compose_gen.validate_scope(rfs_auth, "rfsjson", [{"role": "rustfs", "host_path": str(rfs_bind)}])
                self.assertEqual(nest_real_err.exception.code, "MARKER_INSIDE_BIND")
                nested_real_file.unlink()
                self.assertTrue(compose_gen.validate_scope(rfs_auth, "rfsjson", [{"role": "rustfs", "host_path": str(rfs_bind)}])["valid"])

                # Symlink-to-directory named like an owner marker still fails closed.
                sym_marker = rfs_bind / "bucket" / "web" / ".mega2-owner-sym.json"
                sym_marker.symlink_to(rfs_bind / "bucket" / "web" / ".mega2-scope.json")
                with self.assertRaises(options_schema.ConfigError) as sym_m_err:
                    compose_gen.validate_scope(rfs_auth, "rfsjson", [{"role": "rustfs", "host_path": str(rfs_bind)}])
                self.assertEqual(sym_m_err.exception.code, "MARKER_INSIDE_BIND")
            finally:
                httpd.shutdown()
                httpd.server_close()


class LegacyNetworkAdoptionTests(unittest.TestCase):
    """Legacy unlabeled Compose networks are adopted as external without adding labels."""

    def test_adopt_existing_network_emits_external_without_labels_and_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            auth = Path(tmp) / "secrets" / "alpha"
            auth.mkdir(parents=True)
            config = {
                "services": {"postgres": {"image": "postgres:18"}, "rustfs": {"image": "rustfs/rustfs:1"}},
                "networks": {"default": {}},
                "volumes": {"mega2-data": {}},
            }
            model = compose_gen.model_from_compose_config(
                config,
                "alpha",
                str(auth),
                platform="linux",
                adopt_existing_networks={"default": "alpha_default"},
            )
            self.assertEqual(model["networks"], {"default": {"external": True, "name": "alpha_default"}})
            self.assertEqual(compose_gen.count_label_gaps(model), 0)
            rendered = compose_gen.emit_model(model)
            self.assertIn(
                'networks:\n  default:\n    external: true\n    name: "alpha_default"\n',
                rendered,
            )
            self.assertNotIn("    labels:\n", rendered.split("networks:\n", 1)[1].split("volumes:\n", 1)[0])
            merged = {
                "services": model["services"],
                "networks": {"default": {"external": True, "name": "alpha_default"}},
                "volumes": model["volumes"],
            }
            compose_gen.verify_rendered_config(merged, "alpha", str(auth), platform="linux")

    def test_labels_override_cli_adopts_and_reenters_external_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            auth = root / "secrets" / "alpha"
            auth.mkdir(parents=True)
            cfg_in = root / "in.json"
            out_yml = root / "out.yml"
            cfg_in.write_text(
                json.dumps(
                    {
                        "services": {"mega2": {"image": "genedna/mega2:v0.45.16"}},
                        "networks": {"default": {}},
                        "volumes": {"mega2-data": {}},
                    }
                ),
                encoding="utf-8",
            )
            rc = compose_gen._cli(
                [
                    "labels-override",
                    str(cfg_in),
                    "alpha",
                    str(auth),
                    str(out_yml),
                    "--platform",
                    "linux",
                    "--adopt-existing-network",
                    "default=alpha_default",
                ]
            )
            self.assertEqual(rc, 0)
            first_text = out_yml.read_text(encoding="utf-8")
            self.assertIn(
                'networks:\n  default:\n    external: true\n    name: "alpha_default"\n',
                first_text,
            )

            cfg_reenter = root / "reenter.json"
            out_reenter = root / "reenter.yml"
            cfg_reenter.write_text(
                json.dumps(
                    {
                        "services": {"mega2": {"image": "genedna/mega2:v0.45.16"}},
                        "networks": {"default": {"external": True, "name": "alpha_default"}},
                        "volumes": {"mega2-data": {}},
                    }
                ),
                encoding="utf-8",
            )
            rc2 = compose_gen._cli(
                [
                    "labels-override",
                    str(cfg_reenter),
                    "alpha",
                    str(auth),
                    str(out_reenter),
                    "--platform",
                    "linux",
                ]
            )
            self.assertEqual(rc2, 0)
            second_text = out_reenter.read_text(encoding="utf-8")
            self.assertIn("networks: {}\n", second_text)
            self.assertNotIn("com.mega2.project", second_text.split("networks:", 1)[1].split("volumes:", 1)[0])


if __name__ == "__main__":
    unittest.main()
