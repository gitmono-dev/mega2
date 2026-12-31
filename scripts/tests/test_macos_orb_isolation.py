"""Tests for DL-43 macOS .orb.local:9000 internal port decoupling and parallel isolation."""

from __future__ import annotations

from collections.abc import Callable
import concurrent.futures
import hashlib
import http.server
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

STAGE = Path(__file__).resolve().parents[2]
PY_ROOT = STAGE / "scripts"
if str(PY_ROOT) not in sys.path:
    sys.path.insert(0, str(PY_ROOT))

from deploy_local.py import compose_gen
from deploy_local.py import options_schema

SCRIPT = STAGE / "deploy-local.sh"
ROOT_COMPOSE_NAMES = (
    "linux-megaui-compose.yml",
    "linux-storage-only-compose.yml",
    "macos-orbstack-megaui-compose.yml",
    "macos-orbstack-storage-only-compose.yml",
)


def _bash() -> str:
    for cand in ("/opt/homebrew/bin/bash", "/usr/local/bin/bash", "/bin/bash"):
        if os.path.exists(cand):
            return cand
    return "bash"


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEGA2_") and not k.startswith("DL_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra)
    return env


def _apply_override_to_config(base_cfg: dict, model: dict) -> dict:
    merged = json.loads(json.dumps(base_cfg))
    for section in ("services", "networks", "volumes"):
        src_col = model.get(section) or {}
        dst_col = merged.setdefault(section, {})
        for name, body in src_col.items():
            target = dst_col.setdefault(name, {})
            if "container_name" in body:
                target["container_name"] = body["container_name"]
            if "environment" in body:
                env_dict = target.setdefault("environment", {})
                if isinstance(env_dict, list):
                    parsed = {}
                    for item in env_dict:
                        k, _, v = str(item).partition("=")
                        parsed[k] = v
                    env_dict = parsed
                    target["environment"] = env_dict
                env_dict.update(body["environment"])
            if "labels" in body:
                target.setdefault("labels", {}).update(body["labels"])
    return merged


def _macos_storage_fixture() -> dict:
    return {
        "name": "mega2-macos",
        "services": {
            "postgres": {"image": "postgres:18.7-alpine3.24"},
            "redis": {"image": "redis:8.10.1-alpine3.23"},
            "rustfs": {
                "image": "rustfs/rustfs:1.0.7",
                "container_name": "mega2-rustfs",
            },
            "rustfs-init": {
                "image": "rustfs/rc:v0.1.38",
                "entrypoint": [
                    "/bin/sh",
                    "-c",
                    "/usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity",
                ],
            },
            "mega2": {
                "image": "genedna/mega2:latest",
                "environment": {
                    "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL": "http://mega2-rustfs.orb.local:9000",
                },
            },
        },
        "networks": {"default": {}},
        "volumes": {
            "mega2-postgres": {},
            "mega2-redis": {},
            "mega2-rustfs": {},
            "mega2-data": {},
        },
    }


def _macos_megaui_fixture() -> dict:
    cfg = _macos_storage_fixture()
    cfg["name"] = "mega2-megaui-macos"
    cfg["services"]["mega2"]["environment"] = {
        "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL": "http://rustfs:9000",
        "MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL": "http://mega2-rustfs.orb.local:9000",
    }
    cfg["services"]["website-db-init"] = {"image": "genedna/megaui-db-init:latest"}
    cfg["services"]["megaui-collab"] = {"image": "genedna/megaui-collab:latest"}
    cfg["services"]["megaui-next"] = {
        "image": "genedna/megaui:latest",
        "environment": {
            "S3_ENDPOINT": "http://rustfs:9000",
            "S3_PUBLIC_URL": "http://mega2-rustfs.orb.local:9000/mega2",
        },
    }
    return cfg


def _write_recording_docker(bin_dir: Path, base_cfg: dict) -> Path:
    calls_log = bin_dir / "docker-calls.log"
    calls_log.unlink(missing_ok=True)
    cfg_dump = bin_dir / "cfg-dump.json"
    cfg_dump.write_text(json.dumps(base_cfg), encoding="utf-8")
    stub = bin_dir / "docker"
    stub.write_text(
        f"""#!/usr/bin/env python3
import json, os, sys
log_file = {str(calls_log)!r}
base_cfg = json.loads(open({str(cfg_dump)!r}, encoding="utf-8").read())
args = sys.argv[1:]
with open(log_file, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
if args[:1] == ["compose"] and "config" in args and "--format" in args and "json" in args:
    i = 0
    files = []
    while i < len(args):
        if args[i] == "-f" and i + 1 < len(args):
            files.append(args[i + 1])
            i += 2
        else:
            i += 1
    out = json.loads(json.dumps(base_cfg))
    for path in files[1:]:
        section = None
        svc = None
        sub = None
        for ln in open(path, encoding="utf-8").read().splitlines():
            if ln.startswith("#") or not ln.strip():
                continue
            if not ln.startswith(" "):
                section = ln.rstrip(":")
                svc = None
                sub = None
            elif ln.startswith("  ") and not ln.startswith("    ") and ln.strip().endswith(":"):
                svc = ln.strip()[:-1]
                sub = None
            elif ln.startswith("    ") and not ln.startswith("      ") and ":" in ln:
                k, _, v = ln.strip().partition(":")
                if not v.strip():
                    sub = k
                else:
                    sub = None
                    val = json.loads(v.strip()) if v.strip().startswith('"') else v.strip()
                    out.setdefault(section, {{}}).setdefault(svc, {{}})[k] = val
            elif sub in ("labels", "environment") and ln.startswith("      ") and ":" in ln:
                k_raw, _, v_raw = ln.strip().partition(":")
                k = json.loads(k_raw.strip()) if k_raw.strip().startswith('"') else k_raw.strip()
                v = json.loads(v_raw.strip()) if v_raw.strip().startswith('"') else v_raw.strip()
                out.setdefault(section, {{}}).setdefault(svc, {{}}).setdefault(sub, {{}})[k] = v
    sys.stdout.write(json.dumps(out))
    sys.exit(0)
if args[:2] == ["volume", "inspect"] or args[:1] == ["inspect"]:
    sys.exit(1)
sys.exit(0)
""",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return calls_log


# These fixtures replay apply_stack against a recording Docker CLI: there is no
# daemon to hold write authority and no Mega2 server for the read-only matrix.
# Replace both at their process boundary and check the arguments the hook passes.
# test_postdeploy_hook.py and test_authority_guards_and_repair.py own the real behaviour.
_POST_DEPLOY_MARK = ".post-deploy-called"
_APPLY_BOUNDARY = (
    'dl15_run_guarded() { shift; "$@"; }; '
    'dl_test() { [[ "$#" == 5 && "$1" == --post-deploy && "$2" == --state-dir '
    '&& "$3" == "$AUTHORITY_ROOT" && "$4" == --events '
    '&& "$5" == "$AUTHORITY_ROOT/.post-deploy-events.ndjson" '
    '&& -f "$AUTHORITY_ROOT/scope-labels.yml" ]] || return 1; '
    f'printf "run\\n" >>"$AUTHORITY_ROOT/{_POST_DEPLOY_MARK}"; }}; '
)
_CASE_WORKERS = min(8, os.cpu_count() or 1)


class MacosOrbIsolationTests(unittest.TestCase):
    def _run_cases(self, cases):
        """Run independent cases concurrently and report every failing one by name."""
        self.assertTrue(cases)
        with concurrent.futures.ThreadPoolExecutor(max_workers=_CASE_WORKERS) as pool:
            futures = [(name, args, pool.submit(func, *args)) for name, func, args in cases]
        for name, args, future in futures:
            with self.subTest(case=name, args=args):
                future.result()

    def test_dl43_default_project_and_adopted_legacy_default_preserve_mega2_rustfs(self):
        # Root macOS templates keep expected upstream container & OrbStack endpoint contracts.
        sto_tpl_txt = (STAGE / "macos-orbstack-storage-only-compose.yml").read_text(encoding="utf-8")
        mui_tpl_txt = (STAGE / "macos-orbstack-megaui-compose.yml").read_text(encoding="utf-8")
        self.assertIn("container_name: mega2-rustfs", sto_tpl_txt)
        self.assertIn("MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL: http://rustfs:9000", sto_tpl_txt)
        self.assertIn("MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL: http://mega2-rustfs.orb.local:9000", sto_tpl_txt)
        self.assertIn("container_name: mega2-rustfs", mui_tpl_txt)
        self.assertIn("MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL: http://rustfs:9000", mui_tpl_txt)
        self.assertIn("MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL: http://mega2-rustfs.orb.local:9000", mui_tpl_txt)
        self.assertIn("S3_ENDPOINT: http://rustfs:9000", mui_tpl_txt)
        self.assertIn("S3_PUBLIC_URL: http://mega2-rustfs.orb.local:9000/mega2", mui_tpl_txt)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            auth = str(root / "dep" / "secrets" / "mega2")
            for mode_name, base_cfg in (
                ("storage-only", _macos_storage_fixture()),
                ("megaui", _macos_megaui_fixture()),
            ):
                model = compose_gen.model_from_compose_config(base_cfg, "mega2", auth, platform="macos")
                self.assertEqual(model["services"]["rustfs"]["container_name"], "mega2-rustfs", mode_name)
                merged = _apply_override_to_config(base_cfg, model)
                self.assertEqual(merged["services"]["rustfs"]["container_name"], "mega2-rustfs", mode_name)
                self.assertTrue(compose_gen.verify_rendered_config(merged, "mega2", auth, platform="macos"))
                if mode_name == "storage-only":
                    self.assertEqual(
                        merged["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"],
                        "http://mega2-rustfs.orb.local:9000",
                    )
                else:
                    self.assertEqual(
                        merged["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"],
                        "http://rustfs:9000",
                    )
                    self.assertEqual(
                        merged["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"],
                        "http://mega2-rustfs.orb.local:9000",
                    )
                    self.assertEqual(
                        merged["services"]["megaui-next"]["environment"]["S3_ENDPOINT"],
                        "http://rustfs:9000",
                    )
                    self.assertEqual(
                        merged["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"],
                        "http://mega2-rustfs.orb.local:9000/mega2",
                    )

            state = options_schema.load_state(cli_values={"deployment.platform": "macos"}, environ={})
            self.assertEqual(state["values"]["mega2.object_storage_url"], "http://mega2-rustfs.orb.local:9000")

            # Adopted pre-DL-06 legacy default installs (mega2-megaui-macos / mega2-macos) keep mega2-rustfs & mega2-rustfs.orb.local:9000.
            for legacy_proj, base_cfg in (
                ("mega2-megaui-macos", _macos_megaui_fixture()),
                ("mega2-macos", _macos_storage_fixture()),
            ):
                leg_auth = str(root / "dep" / "secrets" / legacy_proj)
                leg_model = compose_gen.model_from_compose_config(
                    base_cfg,
                    legacy_proj,
                    leg_auth,
                    platform="macos",
                    orb_project="mega2",
                )
                self.assertEqual(leg_model["services"]["rustfs"]["container_name"], "mega2-rustfs")
                self.assertEqual(leg_model["services"]["rustfs"]["labels"]["com.mega2.project"], legacy_proj)
                leg_merged = _apply_override_to_config(base_cfg, leg_model)
                self.assertTrue(
                    compose_gen.verify_rendered_config(
                        leg_merged,
                        legacy_proj,
                        leg_auth,
                        platform="macos",
                        orb_project="mega2",
                    )
                )

            # End-to-end bundled apply_stack for adopted legacy default (DL06_PROJECT_SOURCE=legacy-default).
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
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            try:
                tmp_work = root / "tmpwork"
                tmp_work.mkdir(mode=0o700)
                fake_bin = root / "fake-bin"
                fake_bin.mkdir()
                _write_recording_docker(fake_bin, _macos_megaui_fixture())
                leg_dep = root / "legacy-apply"
                leg_auth_dir = leg_dep / "secrets" / "mega2-megaui-macos"
                proc_leg = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; dl_ensure_modules; tui_init; '
                        'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2-megaui-macos; DL06_PROJECT_SOURCE=legacy-default; '
                        'AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; OVERRIDE_FILE="$3/deploy-local.compose.yml"; '
                        'COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                        'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=megaui; ACCESS=local; '
                        'RECREATE=0; VOLUME_ACTION=create; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                        'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; '
                        'PORT_MEGA2="$7"; PORT_WEB="$7"; PORT_COLLAB="$7"; ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; '
                        'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                        'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; DOWNLOADED_COMPOSE=0; '
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; ' + _APPLY_BOUNDARY + 'apply_stack',
                        "bash",
                        str(SCRIPT),
                        str(leg_dep),
                        str(leg_auth_dir),
                        str(STAGE / "macos-orbstack-megaui-compose.yml"),
                        str(STAGE),
                        str(fake_bin / "cfg-dump.json"),
                        str(srv_port),
                    ],
                    env=_clean_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(proc_leg.returncode, 0, proc_leg.stderr)
                self.assertEqual((leg_auth_dir / _POST_DEPLOY_MARK).read_text(encoding="utf-8"), "run\n")
                leg_lbl = (leg_auth_dir / "scope-labels.yml").read_text(encoding="utf-8")
                self.assertIn('container_name: "mega2-rustfs"', leg_lbl)
                self.assertIn('"com.mega2.project": "mega2-megaui-macos"', leg_lbl)
                self.assertNotIn("mega2-megaui-macos-rustfs", leg_lbl)
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_dl43_non_default_project_rewrites_managed_s3_and_preserves_custom_and_non_s3(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            auth = str(root / "dep" / "secrets" / "team-alpha")

            # Both current templates share the internal and public S3 URLs with the cutover job.
            for current in (_macos_storage_fixture(), _macos_megaui_fixture()):
                for service in ("mega2", "mega2-snowflake-cutover"):
                    current["services"].setdefault(service, {})["environment"] = {
                        "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL": "http://rustfs:9000",
                        "MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL": "http://mega2-rustfs.orb.local:9000",
                    }
                model = compose_gen.model_from_compose_config(current, "team-alpha", auth, platform="macos")
                merged = _apply_override_to_config(current, model)
                for service in ("mega2", "mega2-snowflake-cutover"):
                    env = merged["services"][service]["environment"]
                    self.assertEqual(env["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"], "http://rustfs:9000")
                    self.assertEqual(env["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"], "http://team-alpha-rustfs.orb.local:9000")
                self.assertTrue(compose_gen.verify_rendered_config(merged, "team-alpha", auth, platform="macos", source=current))

            # Legacy storage-only: container_name and ENDPOINT_URL rewritten cleanly.
            sto_base = _macos_storage_fixture()
            sto_model = compose_gen.model_from_compose_config(sto_base, "team-alpha", auth, platform="macos")
            self.assertEqual(sto_model["services"]["rustfs"]["container_name"], "team-alpha-rustfs")
            self.assertEqual(
                sto_model["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"],
                "http://team-alpha-rustfs.orb.local:9000",
            )
            self.assertNotIn("environment", sto_model["services"]["rustfs-init"])
            sto_merged = _apply_override_to_config(sto_base, sto_model)
            self.assertTrue(compose_gen.verify_rendered_config(sto_merged, "team-alpha", auth, platform="macos"))

            # MegaUI: internal http://rustfs:9000 stays unchanged; public .orb.local URLs (including trailing DNS dot & https) rewritten; non-S3 AI_BASE_URL untouched.
            mui_base = _macos_megaui_fixture()
            mui_base["services"]["mega2"]["environment"]["AI_BASE_URL"] = "http://mega2-rustfs.orb.local:8100/v1"
            mui_base["services"]["mega2"]["environment"]["OTHER_AI_URL"] = "http://other-rustfs.orb.local:8100/v1"
            mui_base["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "https://mega2-rustfs.orb.local./custom"
            mui_base["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://mega2-rustfs.orb.local.:9000/mega2"
            mui_model = compose_gen.model_from_compose_config(mui_base, "team-alpha", auth, platform="macos")
            self.assertEqual(mui_model["services"]["rustfs"]["container_name"], "team-alpha-rustfs")
            self.assertEqual(
                mui_model["services"]["mega2"]["environment"],
                {"MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL": "http://team-alpha-rustfs.orb.local:9000/custom"},
            )
            self.assertEqual(
                mui_model["services"]["megaui-next"]["environment"],
                {"S3_PUBLIC_URL": "http://team-alpha-rustfs.orb.local:9000/mega2"},
            )
            mui_merged = _apply_override_to_config(mui_base, mui_model)
            self.assertEqual(mui_merged["services"]["mega2"]["environment"]["AI_BASE_URL"], "http://mega2-rustfs.orb.local:8100/v1")
            self.assertEqual(mui_merged["services"]["mega2"]["environment"]["OTHER_AI_URL"], "http://other-rustfs.orb.local:8100/v1")
            self.assertEqual(mui_merged["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"], "http://rustfs:9000")
            self.assertEqual(mui_merged["services"]["megaui-next"]["environment"]["S3_ENDPOINT"], "http://rustfs:9000")
            self.assertTrue(compose_gen.verify_rendered_config(mui_merged, "team-alpha", auth, platform="macos"))

            # Explicit HTTPS gateway domains remain untouched.
            gw_base = _macos_megaui_fixture()
            gw_base["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "https://git.example.test:10443"
            gw_base["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "https://git.example.test:10443/mega2"
            gw_model = compose_gen.model_from_compose_config(gw_base, "team-alpha", auth, platform="macos")
            self.assertEqual(gw_model["services"]["rustfs"]["container_name"], "team-alpha-rustfs")
            self.assertNotIn("environment", gw_model["services"]["mega2"])
            self.assertNotIn("environment", gw_model["services"]["megaui-next"])
            gw_merged = _apply_override_to_config(gw_base, gw_model)
            self.assertTrue(compose_gen.verify_rendered_config(gw_merged, "team-alpha", auth, platform="macos"))

            # Claude R1 P2-1: Custom user Compose file (my-rustfs) and intentionally shared (shared-rustfs.orb.local).
            custom_base = _macos_megaui_fixture()
            custom_base["services"]["rustfs"]["container_name"] = "my-rustfs"
            custom_base["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://my-rustfs.orb.local:9000"
            custom_base["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://my-rustfs.orb.local:9000/mega2"
            auth_def = str(root / "dep" / "secrets" / "mega2")
            def_custom_model = compose_gen.model_from_compose_config(custom_base, "mega2", auth_def, platform="macos")
            self.assertEqual(def_custom_model["services"]["rustfs"]["container_name"], "my-rustfs")
            self.assertNotIn("environment", def_custom_model["services"]["mega2"])
            def_custom_merged = _apply_override_to_config(custom_base, def_custom_model)
            self.assertEqual(def_custom_merged["services"]["rustfs"]["container_name"], "my-rustfs")
            self.assertTrue(compose_gen.verify_rendered_config(def_custom_merged, "mega2", auth_def, platform="macos"))

            named_custom_model = compose_gen.model_from_compose_config(custom_base, "team-alpha", auth, platform="macos")
            self.assertEqual(named_custom_model["services"]["rustfs"]["container_name"], "team-alpha-rustfs")
            self.assertEqual(
                named_custom_model["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"],
                "http://team-alpha-rustfs.orb.local:9000",
            )
            self.assertEqual(
                named_custom_model["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"],
                "http://team-alpha-rustfs.orb.local:9000/mega2",
            )
            self.assertTrue(
                compose_gen.verify_rendered_config(_apply_override_to_config(custom_base, named_custom_model), "team-alpha", auth, platform="macos")
            )

            shared_base = _macos_storage_fixture()
            shared_base["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"] = "http://shared-rustfs.orb.local:9000"
            for sh_proj, sh_auth in (("mega2", auth_def), ("team-alpha", auth)):
                sh_model = compose_gen.model_from_compose_config(shared_base, sh_proj, sh_auth, platform="macos")
                self.assertNotIn("environment", sh_model["services"]["mega2"])
                self.assertTrue(
                    compose_gen.verify_rendered_config(
                        _apply_override_to_config(shared_base, sh_model), sh_proj, sh_auth, platform="macos", source=shared_base
                    )
                )

            # Codex R3 P2-3: unchanged shared absolute .orb.local. trailing-dot hostnames pass cleanly in both modes.
            shared_dot_sto = _macos_storage_fixture()
            shared_dot_sto["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"] = "http://shared-rustfs.orb.local.:9000"
            shared_dot_mui = _macos_megaui_fixture()
            shared_dot_mui["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://shared-rustfs.orb.local.:9000"
            shared_dot_mui["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://shared-rustfs.orb.local.:9000/mega2"
            for sh_cfg in (shared_dot_sto, shared_dot_mui):
                for sh_proj, sh_auth in (("mega2", auth_def), ("team-alpha", auth)):
                    sh_model = compose_gen.model_from_compose_config(sh_cfg, sh_proj, sh_auth, platform="macos")
                    self.assertNotIn("environment", sh_model["services"]["mega2"])
                    self.assertTrue(
                        compose_gen.verify_rendered_config(
                            _apply_override_to_config(sh_cfg, sh_model), sh_proj, sh_auth, platform="macos", source=sh_cfg
                        )
                    )

            # Linux platform never receives macOS container_name or .orb.local rewrites.
            linux_base = {
                "name": "mega2-linux",
                "services": {
                    "postgres": {"image": "postgres:18.7-alpine3.24"},
                    "redis": {"image": "redis:8.10.1-alpine3.23"},
                    "rustfs": {"image": "rustfs/rustfs:1.0.7"},
                    "mega2": {
                        "image": "genedna/mega2:latest",
                        "environment": {"MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL": "http://127.0.0.1:29000"},
                    },
                },
                "networks": {"default": {}},
                "volumes": {"mega2-data": {}},
            }
            linux_model = compose_gen.model_from_compose_config(linux_base, "team-alpha", auth, platform="linux")
            self.assertNotIn("container_name", linux_model["services"]["rustfs"])
            self.assertNotIn("environment", linux_model["services"]["mega2"])

            # Verify strict final verification failure controls (P1-1 trailing dot, P2-3 !reset null / wrong internal port / missing endpoints).
            base_ok = _apply_override_to_config(
                _macos_megaui_fixture(),
                compose_gen.model_from_compose_config(_macos_megaui_fixture(), "team-alpha", auth, platform="macos"),
            )
            neg_dot = json.loads(json.dumps(base_ok))
            neg_dot["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://mega2-rustfs.orb.local.:9000/mega2"
            neg_own_dot = json.loads(json.dumps(base_ok))
            neg_own_dot["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://team-alpha-rustfs.orb.local.:9000/mega2"
            neg_https_leak = json.loads(json.dumps(base_ok))
            neg_https_leak["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "https://mega2-rustfs.orb.local/mega2"
            neg_https_own = json.loads(json.dumps(base_ok))
            neg_https_own["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "https://team-alpha-rustfs.orb.local"
            neg_https_port = json.loads(json.dumps(base_ok))
            neg_https_port["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "https://team-alpha-rustfs.orb.local:39100"
            neg_reset_null = json.loads(json.dumps(gw_merged))
            del neg_reset_null["services"]["rustfs"]["container_name"]
            neg_default_missing = json.loads(json.dumps(_apply_override_to_config(
                _macos_megaui_fixture(),
                compose_gen.model_from_compose_config(_macos_megaui_fixture(), "mega2", auth_def, platform="macos"),
            )))
            del neg_default_missing["services"]["rustfs"]["container_name"]
            neg_internal_mega2 = json.loads(json.dumps(base_ok))
            neg_internal_mega2["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"] = "http://rustfs:39100"
            neg_internal_redis = json.loads(json.dumps(base_ok))
            neg_internal_redis["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"] = "http://redis:9000"
            neg_internal_web = json.loads(json.dumps(base_ok))
            neg_internal_web["services"]["megaui-next"]["environment"]["S3_ENDPOINT"] = "http://rustfs:39100"
            neg_init_port = json.loads(json.dumps(base_ok))
            neg_init_port["services"]["rustfs-init"]["entrypoint"] = ["/bin/sh", "-c", "/usr/bin/rc alias set local http://rustfs:39100 rustfs secret"]
            neg_missing_pub = json.loads(json.dumps(base_ok))
            del neg_missing_pub["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"]
            neg_blank_pub = json.loads(json.dumps(base_ok))
            neg_blank_pub["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = " "
            neg_split_foreign = json.loads(json.dumps(base_ok))
            neg_split_foreign["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://team-b-rustfs.orb.local:9000"
            # Claude test-gap note: wrong default container_name & rustfs-init tampering with --source
            neg_default_wrong = json.loads(json.dumps(_apply_override_to_config(
                _macos_megaui_fixture(),
                compose_gen.model_from_compose_config(_macos_megaui_fixture(), "mega2", auth_def, platform="macos"),
            )))
            neg_default_wrong["services"]["rustfs"]["container_name"] = "other-rustfs"
            for idx, (bad_proj, bad_auth, bad_doc) in enumerate(
                (
                    ("team-alpha", auth, neg_dot),
                    ("team-alpha", auth, neg_own_dot),
                    ("team-alpha", auth, neg_https_leak),
                    ("team-alpha", auth, neg_https_own),
                    ("team-alpha", auth, neg_https_port),
                    ("team-alpha", auth, neg_reset_null),
                    ("mega2", auth_def, neg_default_missing),
                    ("team-alpha", auth, neg_internal_mega2),
                    ("team-alpha", auth, neg_internal_redis),
                    ("team-alpha", auth, neg_internal_web),
                    ("team-alpha", auth, neg_init_port),
                    ("team-alpha", auth, neg_missing_pub),
                    ("team-alpha", auth, neg_blank_pub),
                    ("team-alpha", auth, neg_split_foreign),
                )
            ):
                with self.assertRaises(options_schema.ConfigError, msg=f"neg[{idx}]") as err:
                    compose_gen.verify_rendered_config(bad_doc, bad_proj, bad_auth, platform="macos")
                self.assertEqual(err.exception.code, "ORB_ISOLATION_MISMATCH", f"neg[{idx}]")
            with self.assertRaises(options_schema.ConfigError, msg="neg_default_wrong") as err_dw:
                compose_gen.verify_rendered_config(
                    neg_default_wrong, "mega2", auth_def, platform="macos", source=_macos_megaui_fixture()
                )
            self.assertEqual(err_dw.exception.code, "ORB_ISOLATION_MISMATCH")

            # Codex R2 P2-1: custom container_name (my-rustfs) with trailing dot on default mega2 & adopted legacy,
            # plus isolated named project rewriting custom dotted hostname.
            custom_dot = _macos_megaui_fixture()
            custom_dot["services"]["rustfs"]["container_name"] = "my-rustfs"
            custom_dot["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://my-rustfs.orb.local.:9000"
            custom_dot["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://my-rustfs.orb.local.:9000/mega2"
            for cust_proj, cust_orb, cust_auth in (
                ("mega2", "mega2", auth_def),
                ("mega2-megaui-macos", "mega2", str(root / "dep" / "secrets" / "mega2-megaui-macos")),
            ):
                c_model = compose_gen.model_from_compose_config(
                    custom_dot, cust_proj, cust_auth, platform="macos", orb_project=cust_orb
                )
                self.assertEqual(c_model["services"]["rustfs"]["container_name"], "my-rustfs")
                c_merged = _apply_override_to_config(custom_dot, c_model)
                self.assertEqual(
                    c_merged["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"],
                    "http://my-rustfs.orb.local:9000",
                )
                self.assertEqual(
                    c_merged["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"],
                    "http://my-rustfs.orb.local:9000/mega2",
                )
                self.assertTrue(
                    compose_gen.verify_rendered_config(
                        c_merged, cust_proj, cust_auth, platform="macos", orb_project=cust_orb, source=custom_dot
                    )
                )
            c_team_model = compose_gen.model_from_compose_config(custom_dot, "team-alpha", auth, platform="macos")
            c_team_merged = _apply_override_to_config(custom_dot, c_team_model)
            self.assertEqual(c_team_merged["services"]["rustfs"]["container_name"], "team-alpha-rustfs")
            self.assertEqual(
                c_team_merged["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"],
                "http://team-alpha-rustfs.orb.local:9000/mega2",
            )
            self.assertTrue(
                compose_gen.verify_rendered_config(c_team_merged, "team-alpha", auth, platform="macos", source=custom_dot)
            )

            # Claude R2 P2-1: working non-S3 configs (local, AWS S3 without endpoint, GCS, omitted optional endpoints)
            # and custom user container (port-less my-rustfs.orb.local / custom port 9100) pass source-aware verify_rendered_config.
            local_cfg = _macos_storage_fixture()
            local_cfg["services"]["mega2"]["environment"] = {"STORAGE_TYPE": "local"}
            aws_cfg = _macos_storage_fixture()
            aws_cfg["services"]["mega2"]["environment"] = {"STORAGE_TYPE": "s3", "S3_BUCKET": "prod"}
            gcs_cfg = _macos_storage_fixture()
            gcs_cfg["services"]["mega2"]["environment"] = {"STORAGE_TYPE": "gcs"}
            no_pub_cfg = _macos_megaui_fixture()
            del no_pub_cfg["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"]
            no_web_ep_cfg = _macos_megaui_fixture()
            del no_web_ep_cfg["services"]["megaui-next"]["environment"]["S3_ENDPOINT"]
            portless_custom = _macos_megaui_fixture()
            portless_custom["services"]["rustfs"]["container_name"] = "my-rustfs"
            portless_custom["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://my-rustfs.orb.local"
            portless_custom["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://my-rustfs.orb.local/mega2"
            alt_port_custom = _macos_megaui_fixture()
            alt_port_custom["services"]["rustfs"]["container_name"] = "my-rustfs"
            alt_port_custom["services"]["rustfs-init"]["entrypoint"] = ["/bin/sh", "-c", "/usr/bin/rc alias set local http://rustfs:9100 rustfs secret"]
            alt_port_custom["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"] = "http://rustfs:9100"
            alt_port_custom["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://my-rustfs.orb.local:9100"
            alt_port_custom["services"]["megaui-next"]["environment"]["S3_ENDPOINT"] = "http://rustfs:9100"
            alt_port_custom["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://my-rustfs.orb.local:9100/mega2"
            for ok_cfg in (local_cfg, aws_cfg, gcs_cfg, no_pub_cfg, no_web_ep_cfg, portless_custom, alt_port_custom):
                ok_model = compose_gen.model_from_compose_config(ok_cfg, "mega2", auth_def, platform="macos")
                ok_merged = _apply_override_to_config(ok_cfg, ok_model)
                self.assertTrue(
                    compose_gen.verify_rendered_config(ok_merged, "mega2", auth_def, platform="macos", source=ok_cfg)
                )

            # Codex R2 P2-2: source-aware verification rejects foreign-host tampering even when matching host-to-host,
            # whitespace-only replacements, and gateway-merge mutations.
            with_src_tamper = json.loads(json.dumps(base_ok))
            with_src_tamper["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://team-b-rustfs.orb.local:9000"
            with_src_tamper["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://team-b-rustfs.orb.local:9000/mega2"
            with_src_gw_tamper = json.loads(json.dumps(gw_merged))
            with_src_gw_tamper["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://team-b-rustfs.orb.local:9000"
            # Codex R4 Note 3: non-port rustfs-init mutation (retaining port 9000) is rejected with --source.
            neg_init_nonport = json.loads(json.dumps(base_ok))
            neg_init_nonport["services"]["rustfs-init"]["entrypoint"] = [
                "/bin/sh",
                "-c",
                "echo changed && /usr/bin/rc alias set local http://rustfs:9000 rustfs rustfs_secret",
            ]
            for src_base, src_bad in (
                (_macos_megaui_fixture(), with_src_tamper),
                (gw_base, with_src_gw_tamper),
                (_macos_megaui_fixture(), neg_blank_pub),
                (_macos_megaui_fixture(), neg_internal_redis),
                (_macos_megaui_fixture(), neg_init_port),
                (_macos_megaui_fixture(), neg_init_nonport),
            ):
                with self.assertRaises(options_schema.ConfigError) as src_err:
                    compose_gen.verify_rendered_config(src_bad, "team-alpha", auth, platform="macos", source=src_base)
                self.assertEqual(src_err.exception.code, "ORB_ISOLATION_MISMATCH")

            # Codex R3 P2-1 & P2-2 & Codex R4 P2-1: adding foreign or whitespace URL into omitted S3 field, deleting services.rustfs,
            # or !reset null on container_name with empty mega2.environment (named OR unnamed rustfs source) all fail with --source,
            # while a genuinely RustFS-free source still passes.
            sto_src = _macos_storage_fixture()
            sto_ok = _apply_override_to_config(sto_src, compose_gen.model_from_compose_config(sto_src, "team-alpha", auth, platform="macos"))
            sto_added_foreign = json.loads(json.dumps(sto_ok))
            sto_added_foreign["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://team-b-rustfs.orb.local:9000"
            sto_added_blank = json.loads(json.dumps(sto_ok))
            sto_added_blank["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = " "
            mui_added_foreign = json.loads(json.dumps(_apply_override_to_config(
                no_pub_cfg, compose_gen.model_from_compose_config(no_pub_cfg, "team-alpha", auth, platform="macos")
            )))
            mui_added_foreign["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://team-b-rustfs.orb.local:9000"
            sto_deleted_rustfs = json.loads(json.dumps(sto_ok))
            del sto_deleted_rustfs["services"]["rustfs"]
            empty_env_src = _macos_storage_fixture()
            empty_env_src["services"]["mega2"]["environment"] = {}
            empty_env_ok = _apply_override_to_config(
                empty_env_src, compose_gen.model_from_compose_config(empty_env_src, "team-alpha", auth, platform="macos")
            )
            empty_env_null_cname = json.loads(json.dumps(empty_env_ok))
            del empty_env_null_cname["services"]["rustfs"]["container_name"]
            unnamed_sto_src = _macos_storage_fixture()
            unnamed_sto_src["services"]["mega2"]["environment"] = {}
            del unnamed_sto_src["services"]["rustfs"]["container_name"]
            unnamed_sto_src["services"]["rustfs"]["ports"] = [{"target": 9000, "published": "9000"}]
            unnamed_sto_team_null = json.loads(json.dumps(_apply_override_to_config(
                unnamed_sto_src, compose_gen.model_from_compose_config(unnamed_sto_src, "team-alpha", auth, platform="macos")
            )))
            del unnamed_sto_team_null["services"]["rustfs"]["container_name"]
            unnamed_sto_def_null = json.loads(json.dumps(_apply_override_to_config(
                unnamed_sto_src, compose_gen.model_from_compose_config(unnamed_sto_src, "mega2", auth_def, platform="macos")
            )))
            del unnamed_sto_def_null["services"]["rustfs"]["container_name"]
            for r3_proj, r3_auth, r3_src, r3_bad in (
                ("team-alpha", auth, sto_src, sto_added_foreign),
                ("team-alpha", auth, sto_src, sto_added_blank),
                ("team-alpha", auth, no_pub_cfg, mui_added_foreign),
                ("team-alpha", auth, sto_src, sto_deleted_rustfs),
                ("team-alpha", auth, empty_env_src, empty_env_null_cname),
                ("team-alpha", auth, unnamed_sto_src, unnamed_sto_team_null),
                ("mega2", auth_def, unnamed_sto_src, unnamed_sto_def_null),
            ):
                with self.assertRaises(options_schema.ConfigError) as r3_err:
                    compose_gen.verify_rendered_config(r3_bad, r3_proj, r3_auth, platform="macos", source=r3_src)
                self.assertEqual(r3_err.exception.code, "ORB_ISOLATION_MISMATCH")

            rustfs_free_src = {
                "name": "mega2-macos",
                "services": {"mega2": {"image": "genedna/mega2:latest", "environment": {"STORAGE_TYPE": "local"}}},
                "networks": {"default": {}},
                "volumes": {},
            }
            rustfs_free_model = compose_gen.model_from_compose_config(rustfs_free_src, "mega2", auth_def, platform="macos")
            self.assertNotIn("rustfs", rustfs_free_model["services"])
            rustfs_free_lbl = compose_gen.write_generated(root / "dep" / "secrets" / "rustfs-free" / "scope-labels.yml", compose_gen.emit_model(rustfs_free_model))
            self.assertEqual(compose_gen.recorded_rustfs_container_status(rustfs_free_lbl.parent), ("absent", ""))
            self.assertIsNone(compose_gen.recorded_rustfs_container_name(rustfs_free_lbl.parent))
            literal_none_lbl = compose_gen.write_generated(
                root / "dep" / "secrets" / "literal-none" / "scope-labels.yml",
                'services:\n  rustfs:\n    container_name: "NONE"\n',
            )
            self.assertEqual(compose_gen.recorded_rustfs_container_status(literal_none_lbl.parent), ("set", "NONE"))
            self.assertEqual(compose_gen.recorded_rustfs_container_name(literal_none_lbl.parent), "NONE")
            self.assertEqual(compose_gen.recorded_rustfs_container_status(root / "dep" / "secrets" / "missing-proj"), ("unrecorded", ""))
            self.assertEqual(compose_gen.recorded_rustfs_container_name(root / "dep" / "secrets" / "missing-proj"), "")
            orb_hdr_mega2 = compose_gen.write_generated(
                root / "dep" / "secrets" / "orb-hdr-mega2" / "scope-labels.yml",
                "# Generated deploy-local override. Root compose files are not modified.\n# mega2-orb-project: mega2\nservices:\n  rustfs:\n    container_name: \"mega2-macos-rustfs\"\n",
            )
            orb_hdr_iso = compose_gen.write_generated(
                root / "dep" / "secrets" / "orb-hdr-iso" / "scope-labels.yml",
                "# Generated deploy-local override. Root compose files are not modified.\n# mega2-orb-project: mega2-macos\nservices:\n  rustfs:\n    container_name: \"mega2-macos-rustfs\"\n",
            )
            orb_hdr_bad = compose_gen.write_generated(
                root / "dep" / "secrets" / "orb-hdr-bad" / "scope-labels.yml",
                "# mega2-orb-project: ../bad\nservices:\n  rustfs:\n    container_name: \"mega2-rustfs\"\n",
            )
            orb_hdr_blank = compose_gen.write_generated(
                root / "dep" / "secrets" / "orb-hdr-blank" / "scope-labels.yml",
                "# mega2-orb-project:\nservices:\n  rustfs:\n    container_name: \"mega2-macos-rustfs\"\n",
            )
            orb_hdr_ws = compose_gen.write_generated(
                root / "dep" / "secrets" / "orb-hdr-ws" / "scope-labels.yml",
                "# mega2-orb-project:   \t \nservices:\n  rustfs:\n    container_name: \"mega2-macos-rustfs\"\n",
            )
            self.assertEqual(compose_gen.recorded_orb_project(orb_hdr_mega2.parent), "mega2")
            self.assertEqual(compose_gen.recorded_orb_project(orb_hdr_iso.parent), "mega2-macos")
            self.assertEqual(compose_gen.recorded_orb_project(rustfs_free_lbl.parent), "")
            self.assertEqual(compose_gen.recorded_orb_project(orb_hdr_bad.parent), "")
            self.assertEqual(compose_gen.recorded_orb_project(orb_hdr_blank.parent), "")
            self.assertEqual(compose_gen.recorded_orb_project(orb_hdr_ws.parent), "")
            self.assertEqual(compose_gen.recorded_orb_project(root / "dep" / "secrets" / "missing-proj"), "")
            self.assertTrue(
                compose_gen.verify_rendered_config(_apply_override_to_config(rustfs_free_src, rustfs_free_model), "mega2", auth_def, platform="macos", source=rustfs_free_src)
            )

            # Codex R2 P2-3: managed https://*.orb.local.:39100 rewrites to http://{project}-rustfs.orb.local:9000
            # while external HTTPS gateway domains (https://example.test:10443) stay intact.
            mui_https_base = _macos_megaui_fixture()
            mui_https_base["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "https://mega2-rustfs.orb.local.:39100"
            mui_https_base["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "https://mega2-rustfs.orb.local./custom"
            mui_https_model = compose_gen.model_from_compose_config(mui_https_base, "team-alpha", auth, platform="macos")
            mui_https_merged = _apply_override_to_config(mui_https_base, mui_https_model)
            self.assertEqual(
                mui_https_merged["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"],
                "http://team-alpha-rustfs.orb.local:9000",
            )
            self.assertEqual(
                mui_https_merged["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"],
                "http://team-alpha-rustfs.orb.local:9000/custom",
            )
            self.assertTrue(
                compose_gen.verify_rendered_config(mui_https_merged, "team-alpha", auth, platform="macos", source=mui_https_base)
            )

    def test_dl43_host_s3_port_remap_keeps_internal_orb_port_9000(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            auth = str(root / "dep" / "secrets" / "team-remap")

            for host_port in (29100, 39000, 41234):
                for proj, expected in (
                    ("mega2", "http://mega2-rustfs.orb.local:9000"),
                    ("team-remap", "http://team-remap-rustfs.orb.local:9000"),
                ):
                    st_mac = options_schema.load_state(
                        cli_values={
                            "deployment.platform": "macos",
                            "deployment.project_name": proj,
                            "ports.rustfs_api": host_port,
                        },
                        environ={},
                    )
                    self.assertEqual(st_mac["values"]["ports.rustfs_api"], host_port)
                    self.assertEqual(st_mac["values"]["mega2.object_storage_url"], expected)

                st_mac_ext = options_schema.load_state(
                    cli_values={
                        "deployment.platform": "macos",
                        "deployment.project_name": "team-remap",
                        "access.scope": "external",
                        "access.domain": "s3.example.test",
                        "ports.rustfs_api": host_port,
                        "ports.gateway_object": 11443,
                    },
                    environ={},
                )
                self.assertEqual(st_mac_ext["values"]["mega2.object_storage_url"], "https://s3.example.test:11443")

                st_linux = options_schema.load_state(
                    cli_values={
                        "deployment.platform": "linux",
                        "deployment.project_name": "team-remap",
                        "ports.rustfs_api": host_port,
                    },
                    environ={},
                )
                self.assertEqual(st_linux["values"]["mega2.object_storage_url"], f"http://127.0.0.1:{host_port}")

            remapped_cfg = _macos_megaui_fixture()
            remapped_cfg["services"]["rustfs"]["ports"] = [{"host_ip": "127.0.0.1", "published": "29100", "target": 9000}]
            remapped_cfg["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://mega2-rustfs.orb.local:29100"
            remapped_cfg["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://mega2-rustfs.orb.local:29100/mega2"
            model = compose_gen.model_from_compose_config(remapped_cfg, "team-remap", auth, platform="macos")
            merged = _apply_override_to_config(remapped_cfg, model)
            self.assertEqual(
                merged["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"],
                "http://team-remap-rustfs.orb.local:9000",
            )
            self.assertEqual(
                merged["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"],
                "http://team-remap-rustfs.orb.local:9000/mega2",
            )
            self.assertTrue(compose_gen.verify_rendered_config(merged, "team-remap", auth, platform="macos"))

            bad_port = json.loads(json.dumps(merged))
            bad_port["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://team-remap-rustfs.orb.local:29100/mega2"
            with self.assertRaises(options_schema.ConfigError) as port_err:
                compose_gen.verify_rendered_config(bad_port, "team-remap", auth, platform="macos")
            self.assertEqual(port_err.exception.code, "ORB_ISOLATION_MISMATCH")

    def test_dl43_dual_project_parallel_rendering_and_dns_length_boundary(self):
        before_hashes = {name: hashlib.sha256((STAGE / name).read_bytes()).hexdigest() for name in ROOT_COMPOSE_NAMES}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_max = "p" + ("0" * 55)
            self.assertEqual(len(proj_max), 56)
            self.assertEqual(len(f"{proj_max}-rustfs"), 63)
            proj_too_long = "p" + ("0" * 56)
            self.assertEqual(len(proj_too_long), 57)

            projects = ("team-a", "team-b", proj_max)
            base_cfg = _macos_megaui_fixture()

            def render_one(proj_name: str):
                auth = str(root / "dep" / "secrets" / proj_name)
                t0 = time.perf_counter()
                model = compose_gen.model_from_compose_config(base_cfg, proj_name, auth, platform="macos")
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                ov_path = compose_gen.write_generated(root / "out" / proj_name / "dl43.yml", compose_gen.emit_model(model))
                merged = _apply_override_to_config(base_cfg, model)
                self.assertTrue(compose_gen.verify_rendered_config(merged, proj_name, auth, platform="macos"))
                return proj_name, model, merged, ov_path.read_text(encoding="utf-8"), elapsed_ms

            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                results = dict((r[0], r[1:]) for r in pool.map(render_one, projects))

            self.assertEqual(results["team-a"][0]["services"]["rustfs"]["container_name"], "team-a-rustfs")
            self.assertEqual(results["team-b"][0]["services"]["rustfs"]["container_name"], "team-b-rustfs")
            self.assertEqual(results[proj_max][0]["services"]["rustfs"]["container_name"], f"{proj_max}-rustfs")
            self.assertEqual(
                results["team-a"][1]["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"],
                "http://team-a-rustfs.orb.local:9000",
            )
            self.assertEqual(
                results["team-b"][1]["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"],
                "http://team-b-rustfs.orb.local:9000",
            )
            self.assertNotIn("team-b", results["team-a"][2])
            self.assertNotIn("team-a", results["team-b"][2])
            for proj_name, (_model, _merged, _yaml, elapsed_ms) in results.items():
                self.assertLess(elapsed_ms, 60.0, proj_name)

            # Codex R1 P2-2: 57-char macOS limit enforced even under access.scope=external and explicit object_storage_url.
            st_linux_long = options_schema.load_state(
                cli_values={"deployment.platform": "linux", "deployment.project_name": proj_too_long},
                environ={},
            )
            self.assertEqual(st_linux_long["values"]["deployment.project_name"], proj_too_long)

            for cli_bad in (
                {"deployment.platform": "macos", "deployment.project_name": proj_too_long},
                {
                    "deployment.platform": "macos",
                    "deployment.project_name": proj_too_long,
                    "access.scope": "external",
                    "access.domain": "example.test",
                },
                {
                    "deployment.platform": "macos",
                    "deployment.project_name": proj_too_long,
                    "mega2.object_storage_url": "https://custom.example.test",
                },
            ):
                with self.assertRaises(options_schema.ConfigError, msg=str(cli_bad)) as schema_err:
                    options_schema.load_state(cli_values=cli_bad, environ={})
                self.assertEqual(schema_err.exception.code, "INVALID_VALUE")

            for sub_args in (
                [
                    "--print-config",
                    "--set", "deployment.platform=macos",
                    "--set", f"deployment.project_name={proj_too_long}",
                    "--set", "access.scope=external",
                    "--set", "access.domain=example.test",
                ],
                [
                    "--dry-run",
                    "--set", "deployment.platform=macos",
                    "--set", f"deployment.project_name={proj_too_long}",
                    "--set", "access.scope=external",
                    "--set", "access.domain=example.test",
                ],
            ):
                proc_cli = subprocess.run(
                    [_bash(), str(SCRIPT), *sub_args],
                    env=_clean_env(HOME=str(root), MEGA2_DEPLOY_DIR=str(root / "cli-dep")),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(proc_cli.returncode, 2, f"{sub_args}: {proc_cli.stderr}")

            bad_auth = root / "bad-long" / "secrets" / proj_too_long
            with self.assertRaises(options_schema.ConfigError) as scope_err:
                compose_gen.validate_scope(bad_auth, proj_too_long, [], platform="macos")
            self.assertEqual(scope_err.exception.code, "INVALID_VALUE")

            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            calls_log = _write_recording_docker(fake_bin, _macos_megaui_fixture())

            bad_dep = root / "bad-apply"
            bad_cli_auth = bad_dep / "secrets" / proj_too_long
            proc_long = subprocess.run(
                [
                    _bash(),
                    "-c",
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; dl_ensure_modules; tui_init; '
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT="$7"; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=megaui; ACCESS=local; '
                    'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; DOWNLOADED_COMPOSE=0; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; ' + _APPLY_BOUNDARY + 'apply_stack',
                    "bash",
                    str(SCRIPT),
                    str(bad_dep),
                    str(bad_cli_auth),
                    str(STAGE / "macos-orbstack-megaui-compose.yml"),
                    str(STAGE),
                    str(fake_bin / "cfg-dump.json"),
                    proj_too_long,
                ],
                env=_clean_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_long.returncode, 2, proc_long.stderr)
            self.assertFalse((bad_cli_auth / "install.lock").exists())
            self.assertFalse(calls_log.exists())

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
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            good_dep = root / "good-apply"
            good_auth = good_dep / "secrets" / "team-a"
            try:
                proc_good = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; dl_ensure_modules; tui_init; '
                        'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=team-a; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                        'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                        'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=megaui; ACCESS=local; '
                        'RECREATE=0; VOLUME_ACTION=create; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                        'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; '
                        'PORT_MEGA2="$7"; PORT_WEB="$7"; PORT_COLLAB="$7"; ADMIN_LIST=mega2; '
                        'FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; '
                        'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                        'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; DOWNLOADED_COMPOSE=0; '
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; ' + _APPLY_BOUNDARY + 'apply_stack',
                        "bash",
                        str(SCRIPT),
                        str(good_dep),
                        str(good_auth),
                        str(STAGE / "macos-orbstack-megaui-compose.yml"),
                        str(STAGE),
                        str(fake_bin / "cfg-dump.json"),
                        str(srv_port),
                    ],
                    env=_clean_env(HOME=str(root), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                    text=True,
                    capture_output=True,
                    check=False,
                )
            finally:
                httpd.shutdown()
                httpd.server_close()
            self.assertEqual(proc_good.returncode, 0, proc_good.stderr)
            self.assertEqual((good_auth / _POST_DEPLOY_MARK).read_text(encoding="utf-8"), "run\n")
            lbl_txt = (good_auth / "scope-labels.yml").read_text(encoding="utf-8")
            self.assertIn('container_name: "team-a-rustfs"', lbl_txt)
            self.assertIn("http://team-a-rustfs.orb.local:9000/mega2", lbl_txt)
            self.assertNotIn("mega2-rustfs.orb.local", lbl_txt)
            self.assertNotIn('container_name: "mega2-rustfs"', lbl_txt)

        after_hashes = {name: hashlib.sha256((STAGE / name).read_bytes()).hexdigest() for name in ROOT_COMPOSE_NAMES}
        self.assertEqual(before_hashes, after_hashes)

    def test_dl43_two_stack_reruns_legacy_explicit_project_and_conflict_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sto_yml = root / "macos-orbstack-storage-only-compose.yml"
            sto_yml.write_text(
                "name: mega2-macos\nservices:\n  mega2:\n    ports: ['8000:8000']\n    environment:\n      MEGA2_ORB: mega2-rustfs.orb.local\n      MEGA_CEDAR__ENFORCEMENT: \"off\"\n",
                encoding="utf-8",
            )
            mui_yml = root / "macos-orbstack-megaui-compose.yml"
            mui_yml.write_text(
                "name: mega2-megaui-macos\nservices:\n  megaui-next:\n    ports: ['3000:3000']\n  mega2:\n    ports: ['8000:8000']\n    environment:\n      MEGA2_ORB: mega2-rustfs.orb.local\n      MEGA_CEDAR__ENFORCEMENT: \"off\"\n",
                encoding="utf-8",
            )
            sto_cfg = _macos_storage_fixture()
            mui_cfg = _macos_megaui_fixture()
            stub_root = root / "fake-bin"
            stub_root.mkdir()
            stub_ids = itertools.count(1)
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)

            # Each case uses its own state directory and is independent of the others,
            # so the cases below run in a bounded pool instead of one long chain.
            cases: list[tuple[str, Callable[..., None], tuple]] = []

            def case(*rows):
                def register(func):
                    for row in rows or ((),):
                        args = row if isinstance(row, tuple) else (row,)
                        cases.append((func.__name__, func, args))
                    return func

                return register

            def make_docker(
                base_cfg: dict,
                live_owner: str = "",
                live_cname: str = "mega2-rustfs",
                retained_volumes: list[str] | None = None,
                unlabeled_volumes: list[str] | None = None,
                occupants: list[tuple[str, str, str] | tuple[str, str, str, str]] | None = None,
                ps_fail_count: int = 0,
                ps_filter_fail_count: int = 0,
                state_ps_fail_after: int = 0,
                state_vol_ls_fail_after: int = 0,
                state_vol_ls_unfiltered_fail: bool = False,
                state_silent_fail: bool = False,
                state_fail_proj: str = "",
            ) -> Path:
                # A private stub per call: its config, log and counters are never shared.
                fake_bin = stub_root / str(next(stub_ids))
                fake_bin.mkdir()
                c_log = _write_recording_docker(fake_bin, base_cfg)
                occ_list: list[tuple[str, str, str, str]] = []
                for item in occupants or []:
                    if len(item) == 4:
                        occ_list.append((item[0], item[1], item[2], item[3]))
                    else:
                        occ_list.append((item[0], item[1], item[2], "False"))
                if live_owner:
                    occ_list.append((live_cname, live_owner, "rustfs", "False"))
                ps_ctr_file = fake_bin / "ps-fail-counter.txt"
                ps_flt_ctr_file = fake_bin / "ps-filter-fail-counter.txt"
                st_ps_ctr_file = fake_bin / "state-ps-counter.txt"
                st_vl_ctr_file = fake_bin / "state-vol-ls-counter.txt"
                all_vols = list(retained_volumes or []) + list(unlabeled_volumes or [])
                if (
                    occ_list
                    or all_vols
                    or ps_fail_count
                    or ps_filter_fail_count
                    or state_ps_fail_after
                    or state_vol_ls_fail_after
                    or state_vol_ls_unfiltered_fail
                ):
                    stub = fake_bin / "docker"
                    orig = stub.read_text(encoding="utf-8")
                    labeled_vols = list(retained_volumes or [])
                    inject = f"""occ_rows = {occ_list!r}
ps_fail_limit = {int(ps_fail_count)!r}
ps_ctr_path = {str(ps_ctr_file)!r}
ps_flt_limit = {int(ps_filter_fail_count)!r}
ps_flt_ctr_path = {str(ps_flt_ctr_file)!r}
st_ps_fail_after = {int(state_ps_fail_after)!r}
st_ps_ctr_path = {str(st_ps_ctr_file)!r}
st_vl_fail_after = {int(state_vol_ls_fail_after)!r}
st_vl_ctr_path = {str(st_vl_ctr_file)!r}
st_vl_unfiltered_fail = {bool(state_vol_ls_unfiltered_fail)!r}
st_silent_fail = {bool(state_silent_fail)!r}
st_fail_proj = {state_fail_proj!r}
labeled_vols = {labeled_vols!r}
all_vols = {all_vols!r}
def _bump_counter(cpath):
    try:
        val = int(open(cpath, encoding="utf-8").read().strip())
    except Exception:
        val = 0
    val += 1
    with open(cpath, "w", encoding="utf-8") as cfh:
        cfh.write(str(val))
    return val
if args == ["ps", "-aq"]:
    if occ_rows or {live_owner!r}:
        sys.stdout.write("cid-live\\n")
    sys.exit(0)
if args[:2] == ["ps", "-a"] and "--filter" not in args and "--format" in args and any("|" in a for a in args):
    if ps_fail_limit > 0 and _bump_counter(ps_ctr_path) <= ps_fail_limit:
        sys.stderr.write("simulated daemon timeout\\n")
        sys.exit(1)
    want_oneoff = any("com.docker.compose.oneoff" in a for a in args)
    for oname, oproj, osvc, ooneoff in occ_rows:
        if want_oneoff:
            sys.stdout.write(f"{{oname}}|{{oproj}}|{{osvc}}|{{ooneoff}}\\n")
        else:
            sys.stdout.write(f"{{oname}}|{{oproj}}|{{osvc}}\\n")
    sys.exit(0)
if args[:1] == ["inspect"]:
    want_oneoff = any("com.docker.compose.oneoff" in a for a in args)
    for oname, oproj, osvc, ooneoff in occ_rows:
        if oname in args:
            if want_oneoff:
                sys.stdout.write(f"/{{oname}}|{{oproj}}|{{osvc}}|{{ooneoff}}\\n")
            else:
                sys.stdout.write(f"/{{oname}}|{{oproj}}|{{osvc}}\\n")
            sys.exit(0)
    sys.exit(1)
if args[:2] == ["volume", "inspect"]:
    for vname in all_vols:
        if vname in args:
            sys.exit(0)
    sys.stderr.write("Error response from daemon: get volume: no such volume\\n")
    sys.exit(1)
if args[:2] == ["volume", "ls"]:
    if "--filter" not in args:
        if st_vl_unfiltered_fail:
            if st_silent_fail:
                sys.exit(24)
            sys.stderr.write("daemon volume ls unfiltered timeout\\n")
            sys.exit(26)
        if all_vols:
            sys.stdout.write("\\n".join(all_vols) + "\\n")
        sys.exit(0)
    v_proj = ""
    for a in args:
        if a.startswith("label=com.docker.compose.project="):
            v_proj = a.rsplit("=", 1)[1]
    if st_vl_fail_after > 0 and not v_proj.startswith("dl06-filter-probe-") and (not st_fail_proj or v_proj == st_fail_proj):
        if _bump_counter(st_vl_ctr_path) >= st_vl_fail_after:
            if st_silent_fail:
                sys.exit(24)
            sys.stderr.write("daemon volume ls filtered timeout\\n")
            sys.exit(26)
    out_v = []
    for vname in labeled_vols:
        proj_prefix = vname.partition("_")[0]
        if v_proj == proj_prefix:
            out_v.append(vname)
    if out_v:
        sys.stdout.write("\\n".join(out_v) + "\\n")
    sys.exit(0)
if args[:1] == ["ps"] and "label=com.docker.compose.project=" in " ".join(args):
    proj_flt = ""
    svc_filters = []
    for a in args:
        if a.startswith("label=com.docker.compose.project="):
            proj_flt = a.rsplit("=", 1)[1]
        elif a.startswith("label=com.docker.compose.service="):
            svc_filters.append(a.rsplit("=", 1)[1])
    if st_ps_fail_after > 0 and args[:2] == ["ps", "-aq"] and not svc_filters and not proj_flt.startswith("dl06-filter-probe-") and (not st_fail_proj or proj_flt == st_fail_proj):
        if _bump_counter(st_ps_ctr_path) >= st_ps_fail_after:
            if st_silent_fail:
                sys.exit(24)
            sys.stderr.write("daemon state ps timeout\\n")
            sys.exit(25)
    if ps_flt_limit > 0 and args[:2] == ["ps", "-a"] and svc_filters == ["rustfs"] and "--format" in args and any("{{{{.Names}}}}" in a for a in args):
        if _bump_counter(ps_flt_ctr_path) <= ps_flt_limit:
            sys.stderr.write("filtered rustfs timeout\\n")
            sys.exit(24)
    want_oneoff = any("com.docker.compose.oneoff" in a for a in args)
    live_svcs = {set(base_cfg.get("services", {}).keys())!r}
    matched_rows = []
    for oname, oproj, osvc, ooneoff in occ_rows:
        if oproj == proj_flt and (not svc_filters or osvc in svc_filters):
            matched_rows.append((oname, ooneoff))
    if matched_rows:
        if svc_filters == ["rustfs"]:
            for oname, ooneoff in matched_rows:
                sys.stdout.write((f"{{oname}}|{{ooneoff}}" if want_oneoff else oname) + "\\n")
        else:
            sys.stdout.write("cid-live\\n")
        sys.exit(0)
    if {live_owner!r} and proj_flt == {live_owner!r}:
        if not svc_filters or any(sf in live_svcs for sf in svc_filters):
            if svc_filters == ["rustfs"]:
                sys.stdout.write((f"{{{live_cname!r}}}|False" if want_oneoff else {live_cname!r}) + "\\n")
            else:
                sys.stdout.write("cid-live\\n")
    sys.exit(0)
"""
                    stub.write_text(orig.replace("args = sys.argv[1:]\n", "args = sys.argv[1:]\n" + inject), encoding="utf-8")
                    stub.chmod(0o755)
                return c_log

            def run_seq(
                dep_dir: Path,
                tpl_path: Path,
                base_cfg: dict,
                explicit_proj: str = "",
                live_owner: str = "",
                live_cname: str = "mega2-rustfs",
                retained_volumes: list[str] | None = None,
                unlabeled_volumes: list[str] | None = None,
                occupants: list[tuple[str, str, str] | tuple[str, str, str, str]] | None = None,
                ps_fail_count: int = 0,
                ps_filter_fail_count: int = 0,
                state_ps_fail_after: int = 0,
                state_vol_ls_fail_after: int = 0,
                state_vol_ls_unfiltered_fail: bool = False,
                state_silent_fail: bool = False,
                state_fail_proj: str = "",
            ):
                fake_bin = make_docker(
                    base_cfg,
                    live_owner=live_owner,
                    live_cname=live_cname,
                    retained_volumes=retained_volumes,
                    unlabeled_volumes=unlabeled_volumes,
                    occupants=occupants,
                    ps_fail_count=ps_fail_count,
                    ps_filter_fail_count=ps_filter_fail_count,
                    state_ps_fail_after=state_ps_fail_after,
                    state_vol_ls_fail_after=state_vol_ls_fail_after,
                    state_vol_ls_unfiltered_fail=state_vol_ls_unfiltered_fail,
                    state_silent_fail=state_silent_fail,
                    state_fail_proj=state_fail_proj,
                ).parent
                extra_env = {}
                if explicit_proj:
                    extra_env["DL_PROJECT"] = explicit_proj
                proc = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                        'HOST_OS=macos; dl06_resolve_scope; prepare_deployment "$2"; '
                        'dl06_stamp_scope_labels; docker_compose config --format json >"$TMP_DIR/final.json"; '
                        'dl06_verify_final_labels "$TMP_DIR/final.json"; '
                        'mkdir -p "$AUTHORITY_ROOT"; cp "$TMP_DIR/dl06-labels.yml" "$AUTHORITY_ROOT/scope-labels.yml"; '
                        'python3 -I -B -c \'import json,sys; d=json.load(open(sys.argv[1])); sv=d.get("services",{}); m2e=(sv.get("mega2",{}).get("environment") or {}); uie=(sv.get("megaui-next",{}).get("environment") or {}); print("PROJECT=" + sys.argv[2]); print("SOURCE=" + sys.argv[3]); print("RUSTFS=" + str(sv.get("rustfs",{}).get("container_name",""))); print("S3_EP=" + str(m2e.get("MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL",""))); print("S3_PUB=" + str(m2e.get("MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL",""))); print("S3_UI_PUB=" + str(uie.get("S3_PUBLIC_URL","")))\' '
                        '"$TMP_DIR/final.json" "$PROJECT" "$DL06_PROJECT_SOURCE"',
                        "bash",
                        str(SCRIPT),
                        str(tpl_path),
                    ],
                    env=_clean_env(
                        HOME=str(root / "home"),
                        MEGA2_DEPLOY_DIR=str(dep_dir),
                        TMPDIR=str(tmp_work),
                        PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                        **extra_env,
                    ),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                return proc

            # Sequence 1 (Codex R2 P1-1): Storage first -> Add MegaUI -> Repeat MegaUI

            @case()
            def storage_then_megaui():
                dep1 = root / "seq-sto-first"
                r1 = run_seq(dep1, sto_yml, sto_cfg)
                self.assertEqual(r1.returncode, 0, r1.stderr)
                self.assertIn("PROJECT=mega2\n", r1.stdout)
                self.assertIn("RUSTFS=mega2-rustfs\n", r1.stdout)

                r2 = run_seq(dep1, mui_yml, mui_cfg)
                self.assertEqual(r2.returncode, 0, r2.stderr)
                self.assertIn("PROJECT=mega2-megaui-macos\n", r2.stdout)
                self.assertIn("SOURCE=mode-isolated\n", r2.stdout)
                self.assertIn("RUSTFS=mega2-megaui-macos-rustfs\n", r2.stdout)

                r3 = run_seq(dep1, mui_yml, mui_cfg)
                self.assertEqual(r3.returncode, 0, r3.stderr)
                self.assertIn("PROJECT=mega2-megaui-macos\n", r3.stdout)
                self.assertIn("RUSTFS=mega2-megaui-macos-rustfs\n", r3.stdout)

            # Sequence 2 (Codex R2 P1-1): MegaUI first -> Add Storage -> Repeat Storage

            @case()
            def megaui_then_storage():
                dep2 = root / "seq-mui-first"
                m1 = run_seq(dep2, mui_yml, mui_cfg)
                self.assertEqual(m1.returncode, 0, m1.stderr)
                self.assertIn("PROJECT=mega2\n", m1.stdout)
                self.assertIn("RUSTFS=mega2-rustfs\n", m1.stdout)

                m2 = run_seq(dep2, sto_yml, sto_cfg)
                self.assertEqual(m2.returncode, 0, m2.stderr)
                self.assertIn("PROJECT=mega2-macos\n", m2.stdout)
                self.assertIn("SOURCE=mode-isolated\n", m2.stdout)
                self.assertIn("RUSTFS=mega2-macos-rustfs\n", m2.stdout)

                m3 = run_seq(dep2, sto_yml, sto_cfg)
                self.assertEqual(m3.returncode, 0, m3.stderr)
                self.assertIn("PROJECT=mega2-macos\n", m3.stdout)
                self.assertIn("RUSTFS=mega2-macos-rustfs\n", m3.stdout)

            # Sequence 3 (Codex R2 P1-1 + Claude R2 P2-2 Case 2): Legacy storage first -> Adopt Storage -> Add MegaUI -> Repeat both

            @case()
            def legacy_storage_then_megaui():
                dep3 = root / "seq-legacy-first"
                leg_sto_sec = dep3 / "secrets" / "mega2-macos"
                leg_sto_sec.mkdir(parents=True, mode=0o700)
                (leg_sto_sec / "deploy-local.compose.yml").write_text("services:\n  mega2:\n    environment:\n      MEGA_OCI__ENABLED: \"true\"\n", encoding="utf-8")

                l1 = run_seq(dep3, sto_yml, sto_cfg)
                self.assertEqual(l1.returncode, 0, l1.stderr)
                self.assertIn("PROJECT=mega2-macos\n", l1.stdout)
                self.assertIn("SOURCE=legacy-default\n", l1.stdout)
                self.assertIn("RUSTFS=mega2-rustfs\n", l1.stdout)

                l2 = run_seq(dep3, mui_yml, mui_cfg)
                self.assertEqual(l2.returncode, 0, l2.stderr)
                self.assertIn("PROJECT=mega2-megaui-macos\n", l2.stdout)
                self.assertIn("SOURCE=mode-isolated\n", l2.stdout)
                self.assertIn("RUSTFS=mega2-megaui-macos-rustfs\n", l2.stdout)

                l3 = run_seq(dep3, sto_yml, sto_cfg)
                self.assertEqual(l3.returncode, 0, l3.stderr)
                self.assertIn("PROJECT=mega2-macos\n", l3.stdout)
                self.assertIn("RUSTFS=mega2-rustfs\n", l3.stdout)

                l4 = run_seq(dep3, mui_yml, mui_cfg)
                self.assertEqual(l4.returncode, 0, l4.stderr)
                self.assertIn("PROJECT=mega2-megaui-macos\n", l4.stdout)
                self.assertIn("RUSTFS=mega2-megaui-macos-rustfs\n", l4.stdout)

            # Claude R2 P2-2 Case 1: Explicit deployment.project_name on adopted legacy install preserves mega2-rustfs;
            # fresh explicit install gets mega2-megaui-macos-rustfs; two claimants stop with ORB_CONTAINER_CONFLICT (exit 2).

            @case()
            def explicit_project_on_legacy():
                dep4 = root / "seq-explicit-legacy"
                leg_mui_sec = dep4 / "secrets" / "mega2-megaui-macos"
                leg_mui_sec.mkdir(parents=True, mode=0o700)
                (leg_mui_sec / "deploy-local.compose.yml").write_text("services:\n  megaui-next:\n    environment:\n      MEGA2_LEGACY: \"1\"\n", encoding="utf-8")
                e_adopt = run_seq(dep4, mui_yml, mui_cfg, explicit_proj="mega2-megaui-macos", live_owner="mega2-megaui-macos")
                self.assertEqual(e_adopt.returncode, 0, e_adopt.stderr)
                self.assertIn("PROJECT=mega2-megaui-macos\n", e_adopt.stdout)
                self.assertIn("RUSTFS=mega2-rustfs\n", e_adopt.stdout)

                dep5 = root / "seq-explicit-fresh"
                e_fresh = run_seq(dep5, mui_yml, mui_cfg, explicit_proj="mega2-megaui-macos")
                self.assertEqual(e_fresh.returncode, 0, e_fresh.stderr)
                self.assertIn("PROJECT=mega2-megaui-macos\n", e_fresh.stdout)
                self.assertIn("RUSTFS=mega2-megaui-macos-rustfs\n", e_fresh.stdout)

                # Explicit unified mega2 while live/disk legacy mega2-megaui-macos already owns mega2-rustfs -> exit 2 ORB_CONTAINER_CONFLICT.
                e_conflict = run_seq(dep4, mui_yml, mui_cfg, explicit_proj="mega2", live_owner="mega2-megaui-macos")
                self.assertEqual(e_conflict.returncode, 2, e_conflict.stderr)
                self.assertIn("ORB_CONTAINER_CONFLICT", e_conflict.stderr)

            # Codex R3 P1-1 & Claude R3 P2-2: Adopted legacy mega2-macos and mega2-megaui-macos with custom my-rustfs
            # (including trailing dot) preserve my-rustfs across initial adoption, live container upgrade, and reruns.
            custom_sto_cfg = _macos_storage_fixture()
            custom_sto_cfg["services"]["rustfs"]["container_name"] = "my-rustfs"
            custom_sto_cfg["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"] = "http://my-rustfs.orb.local.:9000"
            custom_mui_cfg = _macos_megaui_fixture()
            custom_mui_cfg["services"]["rustfs"]["container_name"] = "my-rustfs"
            custom_mui_cfg["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://my-rustfs.orb.local.:9000"
            custom_mui_cfg["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://my-rustfs.orb.local.:9000/mega2"
            @case(*(
                ("mega2-macos", sto_yml, custom_sto_cfg, "services:\n  mega2:\n    environment:\n      MEGA_OCI__ENABLED: \"true\"\n"),
                ("mega2-megaui-macos", mui_yml, custom_mui_cfg, "services:\n  megaui-next:\n    environment:\n      MEGA2_LEGACY: \"1\"\n"),
            ))
            def legacy_custom_container_name(leg_name, tpl_p, cfg_obj, ov_txt):
                dep_c = root / f"cust-leg-{leg_name}"
                sec_c = dep_c / "secrets" / leg_name
                sec_c.mkdir(parents=True, mode=0o700)
                (sec_c / "deploy-local.compose.yml").write_text(ov_txt, encoding="utf-8")
                c1 = run_seq(dep_c, tpl_p, cfg_obj, live_owner=leg_name, live_cname="my-rustfs")
                self.assertEqual(c1.returncode, 0, c1.stderr)
                self.assertIn(f"PROJECT={leg_name}\n", c1.stdout)
                self.assertIn("RUSTFS=my-rustfs\n", c1.stdout)
                c2 = run_seq(dep_c, tpl_p, cfg_obj)
                self.assertEqual(c2.returncode, 0, c2.stderr)
                self.assertIn(f"PROJECT={leg_name}\n", c2.stdout)
                self.assertIn("RUSTFS=my-rustfs\n", c2.stdout)
                c3 = run_seq(dep_c, tpl_p, cfg_obj, explicit_proj=leg_name)
                self.assertEqual(c3.returncode, 0, c3.stderr)
                self.assertIn("RUSTFS=my-rustfs\n", c3.stdout)

            # Codex R3 P1-2: Collision guard catches ANY shared target container name in both orders (custom my-rustfs <-> explicit my,
            # custom mega2-megaui-macos-rustfs <-> isolated mega2-megaui-macos, and live container owner).

            @case()
            def custom_then_explicit_collision():
                dep_coll_a = root / "coll-custom-then-explicit"
                ca1 = run_seq(dep_coll_a, mui_yml, custom_mui_cfg)
                self.assertEqual(ca1.returncode, 0, ca1.stderr)
                self.assertIn("RUSTFS=my-rustfs\n", ca1.stdout)
                ca2 = run_seq(dep_coll_a, mui_yml, mui_cfg, explicit_proj="my")
                self.assertEqual(ca2.returncode, 2, ca2.stderr)
                self.assertIn("ORB_CONTAINER_CONFLICT", ca2.stderr)
                self.assertIn("my-rustfs", ca2.stderr)

            @case()
            def explicit_then_custom_collision():
                dep_coll_b = root / "coll-explicit-then-custom"
                cb1 = run_seq(dep_coll_b, mui_yml, mui_cfg, explicit_proj="my")
                self.assertEqual(cb1.returncode, 0, cb1.stderr)
                self.assertIn("RUSTFS=my-rustfs\n", cb1.stdout)
                cb2 = run_seq(dep_coll_b, mui_yml, custom_mui_cfg)
                self.assertEqual(cb2.returncode, 2, cb2.stderr)
                self.assertIn("ORB_CONTAINER_CONFLICT", cb2.stderr)

            @case()
            def custom_name_blocks_isolated_name():
                dep_coll_iso = root / "coll-custom-iso"
                custom_iso_cfg = _macos_storage_fixture()
                custom_iso_cfg["services"]["rustfs"]["container_name"] = "mega2-megaui-macos-rustfs"
                ci1 = run_seq(dep_coll_iso, sto_yml, custom_iso_cfg)
                self.assertEqual(ci1.returncode, 0, ci1.stderr)
                self.assertIn("RUSTFS=mega2-megaui-macos-rustfs\n", ci1.stdout)
                ci2 = run_seq(dep_coll_iso, mui_yml, mui_cfg)
                self.assertEqual(ci2.returncode, 2, ci2.stderr)
                self.assertIn("ORB_CONTAINER_CONFLICT", ci2.stderr)

            # Claude R3 P2-1: Leftover stopped volume from an un-adopted stack does not block or deadlock existing owners.

            @case()
            def leftover_volumes():
                dep_left = root / "leftover-vol-ok"
                left_vols = ["mega2-megaui-macos_mega2-postgres", "mega2-macos_mega2-postgres"]
                lv1 = run_seq(dep_left, mui_yml, mui_cfg, explicit_proj="mega2-megaui-macos", retained_volumes=left_vols)
                self.assertEqual(lv1.returncode, 0, lv1.stderr)
                self.assertIn("RUSTFS=mega2-rustfs\n", lv1.stdout)
                lv2 = run_seq(dep_left, mui_yml, mui_cfg, explicit_proj="mega2-megaui-macos", retained_volumes=left_vols)
                self.assertEqual(lv2.returncode, 0, lv2.stderr)
                self.assertIn("RUSTFS=mega2-rustfs\n", lv2.stdout)

            @case()
            def leftover_volumes_of_both_projects():
                dep_both_vols = root / "leftover-both-vols"
                both_vols = ["mega2-megaui-macos_mega2-postgres", "mega2_mega2-postgres"]
                bv_ambig = run_seq(dep_both_vols, mui_yml, mui_cfg, retained_volumes=both_vols)
                self.assertEqual(bv_ambig.returncode, 2)
                bv_leg = run_seq(dep_both_vols, mui_yml, mui_cfg, explicit_proj="mega2-megaui-macos", retained_volumes=both_vols)
                self.assertEqual(bv_leg.returncode, 0, bv_leg.stderr)
                self.assertIn("RUSTFS=mega2-rustfs\n", bv_leg.stdout)
                dep_both_vols2 = root / "leftover-both-vols-uni"
                bv_uni = run_seq(dep_both_vols2, mui_yml, mui_cfg, explicit_proj="mega2", retained_volumes=both_vols)
                self.assertEqual(bv_uni.returncode, 0, bv_uni.stderr)
                self.assertIn("RUSTFS=mega2-rustfs\n", bv_uni.stdout)

            # Codex R4 P1-1: Standalone container (unlabeled) and wrong-service container fail ORB_CONTAINER_CONFLICT (exit 2),
            # while same-project service=rustfs allows reuse (and Note 1 suggests moving aside scope-labels.yml).

            @case()
            def occupant_ownership():
                occ_dep = root / "occ-checks"
                occ_standalone = run_seq(occ_dep, mui_yml, mui_cfg, explicit_proj="team-a", occupants=[("team-a-rustfs", "", "")])
                self.assertEqual(occ_standalone.returncode, 2, occ_standalone.stderr)
                self.assertIn("ORB_CONTAINER_CONFLICT", occ_standalone.stderr)

                occ_wrong_svc = run_seq(occ_dep, mui_yml, mui_cfg, explicit_proj="team-a", occupants=[("team-a-rustfs", "team-a", "worker")])
                self.assertEqual(occ_wrong_svc.returncode, 2, occ_wrong_svc.stderr)
                self.assertIn("ORB_CONTAINER_CONFLICT", occ_wrong_svc.stderr)

                occ_same_rustfs = run_seq(occ_dep, mui_yml, mui_cfg, explicit_proj="team-a", occupants=[("team-a-rustfs", "team-a", "rustfs")])
                self.assertEqual(occ_same_rustfs.returncode, 0, occ_same_rustfs.stderr)
                self.assertIn("RUSTFS=team-a-rustfs\n", occ_same_rustfs.stdout)

            # Codex R4 P1-2: Mixed-case My-RustFS vs my-rustfs collides in both orders and against live Docker occupants.
            mixed_sto = _macos_storage_fixture()
            mixed_sto["services"]["rustfs"]["container_name"] = "My-RustFS"
            mixed_sto["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"] = "http://My-RustFS.orb.local.:9000"

            @case()
            def mixed_case_saved_claim():
                dep_mix_a = root / "coll-mixed-a"
                mx_a1 = run_seq(dep_mix_a, sto_yml, mixed_sto)
                self.assertEqual(mx_a1.returncode, 0, mx_a1.stderr)
                self.assertIn("RUSTFS=My-RustFS\n", mx_a1.stdout)
                mx_a2 = run_seq(dep_mix_a, mui_yml, mui_cfg, explicit_proj="my")
                self.assertEqual(mx_a2.returncode, 2, mx_a2.stderr)
                self.assertIn("ORB_CONTAINER_CONFLICT", mx_a2.stderr)
                self.assertIn("scope-labels.yml", mx_a2.stderr)

            @case()
            def mixed_case_target_claim():
                dep_mix_b = root / "coll-mixed-b"
                mx_b1 = run_seq(dep_mix_b, mui_yml, mui_cfg, explicit_proj="my")
                self.assertEqual(mx_b1.returncode, 0, mx_b1.stderr)
                mx_b2 = run_seq(dep_mix_b, sto_yml, mixed_sto)
                self.assertEqual(mx_b2.returncode, 2, mx_b2.stderr)
                self.assertIn("ORB_CONTAINER_CONFLICT", mx_b2.stderr)

            @case()
            def mixed_case_live_occupant():
                mx_live = run_seq(root / "coll-mixed-live", mui_yml, mui_cfg, explicit_proj="my", occupants=[("My-RustFS", "mega2", "rustfs")])
                self.assertEqual(mx_live.returncode, 2, mx_live.stderr)
                self.assertIn("ORB_CONTAINER_CONFLICT", mx_live.stderr)

            # Claude R4 Note 3 (test gaps):
            # (1) Wizard forwards --source to dl06_verify_final_labels (catches omitted-field injection that passes without --source).

            @case()
            def wizard_forwards_source():
                fake_bin = make_docker(sto_cfg).parent
                src_fwd_proc = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                        'HOST_OS=macos; dl06_resolve_scope; prepare_deployment "$2"; '
                        'dl06_stamp_scope_labels; docker_compose config --format json >"$TMP_DIR/final.json"; '
                        'python3 -I -B -c \'import json,sys; d=json.load(open(sys.argv[1])); d["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"]="http://team-b-rustfs.orb.local:9000"; open(sys.argv[1],"w").write(json.dumps(d))\' "$TMP_DIR/final.json"; '
                        'dl06_verify_final_labels "$TMP_DIR/final.json"',
                        "bash",
                        str(SCRIPT),
                        str(sto_yml),
                    ],
                    env=_clean_env(HOME=str(root / "home"), MEGA2_DEPLOY_DIR=str(root / "wiz-src-fwd"), TMPDIR=str(tmp_work), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(src_fwd_proc.returncode, 2, src_fwd_proc.stderr)
                self.assertIn("ORB_ISOLATION_MISMATCH", src_fwd_proc.stderr)

            # (2) Existing live container lookup without saved secrets/<proj> distinguishes mega2-megaui-macos-rustfs from legacy mega2-rustfs.

            @case()
            def live_container_without_saved_state():
                dep_live_only = root / "live-no-disk"
                ln_iso = run_seq(
                    dep_live_only,
                    mui_yml,
                    mui_cfg,
                    explicit_proj="mega2-megaui-macos",
                    occupants=[("mega2-megaui-macos-rustfs", "mega2-megaui-macos", "rustfs")],
                )
                self.assertEqual(ln_iso.returncode, 0, ln_iso.stderr)
                self.assertIn("RUSTFS=mega2-megaui-macos-rustfs\n", ln_iso.stdout)
                dep_live_leg = root / "live-no-disk-leg"
                ln_leg = run_seq(
                    dep_live_leg,
                    mui_yml,
                    mui_cfg,
                    explicit_proj="mega2-megaui-macos",
                    occupants=[("mega2-rustfs", "mega2-megaui-macos", "rustfs")],
                )
                self.assertEqual(ln_leg.returncode, 0, ln_leg.stderr)
                self.assertIn("RUSTFS=mega2-rustfs\n", ln_leg.stdout)

            # Codex R5 P1-1: Multi-occupant ordering and mixed-case foreign/standalone alias never hide conflicts.
            @case(*(
                [("team-a-RustFS", "team-a", "rustfs"), ("team-a-rustfs", "", "")],
                [("team-a-rustfs", "", ""), ("team-a-RustFS", "team-a", "rustfs")],
                [("team-a-rustfs", "team-a", "rustfs"), ("team-a-RustFS", "other-proj", "rustfs")],
            ))
            def multiple_occupants(multi_occ):
                mo_res = run_seq(root / "multi-occ-dep", mui_yml, mui_cfg, explicit_proj="team-a", occupants=multi_occ)
                self.assertEqual(mo_res.returncode, 2, mo_res.stderr)
                mo_err = json.loads(mo_res.stderr.splitlines()[0])
                self.assertEqual(mo_err["error"]["code"], "ORB_CONTAINER_CONFLICT")

            # Codex R9 P1-1: Transient Docker ps -a failure retries and catches case-only conflict;
            # persistent failure stops with ORB_CONTAINER_CHECK_FAILED before wipe/stamping/verify;
            # clean empty inventory passes.

            @case()
            def transient_listing_failure():
                mo_retry = run_seq(
                    root / "ps-retry-dep",
                    mui_yml,
                    mui_cfg,
                    explicit_proj="team-a",
                    occupants=[("team-a-RustFS", "", "")],
                    ps_fail_count=1,
                )
                self.assertEqual(mo_retry.returncode, 2, mo_retry.stderr)
                self.assertEqual(json.loads(mo_retry.stderr.splitlines()[0])["error"]["code"], "ORB_CONTAINER_CONFLICT")
                self.assertFalse((root / "ps-retry-dep" / "secrets" / "team-a" / "scope-labels.yml").exists())

            @case()
            def persistent_listing_failure():
                mo_persist = run_seq(
                    root / "ps-persist-dep",
                    mui_yml,
                    mui_cfg,
                    explicit_proj="team-a",
                    occupants=[("team-a-RustFS", "", "")],
                    ps_fail_count=5,
                )
                self.assertEqual(mo_persist.returncode, 2, mo_persist.stderr)
                mo_p_err = json.loads(mo_persist.stderr.splitlines()[0])
                self.assertEqual(mo_p_err["error"]["code"], "ORB_CONTAINER_CHECK_FAILED")
                self.assertIn("simulated daemon timeout", mo_p_err["error"]["message"])
                self.assertFalse((root / "ps-persist-dep" / "secrets" / "team-a" / "scope-labels.yml").exists())

            wipe_cfg_json = root / "wipe-cfg.json"
            wipe_cfg_json.write_text(json.dumps(mui_cfg), encoding="utf-8")

            @case()
            def persistent_listing_failure_before_wipe():
                dep_wipe_fail = root / "ps-persist-wipe-dep"
                auth_wipe_fail = dep_wipe_fail / "secrets" / "team-a"
                wipe_log = make_docker(mui_cfg, occupants=[("team-a-RustFS", "", "")], ps_fail_count=5)
                fake_bin = wipe_log.parent
                proc_wipe_fail = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; dl_ensure_modules; tui_init; '
                        'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=team-a; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                        'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                        'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=megaui; ACCESS=local; '
                        'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                        'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                        'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                        'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; DOWNLOADED_COMPOSE=0; '
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; ' + _APPLY_BOUNDARY + 'apply_stack',
                        "bash",
                        str(SCRIPT),
                        str(dep_wipe_fail),
                        str(auth_wipe_fail),
                        str(mui_yml),
                        str(root),
                        str(wipe_cfg_json),
                    ],
                    env=_clean_env(
                        HOME=str(root / "home"),
                        MEGA2_DEPLOY_DIR=str(dep_wipe_fail),
                        TMPDIR=str(tmp_work),
                        PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    ),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(proc_wipe_fail.returncode, 2, proc_wipe_fail.stderr)
                pw_err = json.loads(proc_wipe_fail.stderr.splitlines()[0])
                self.assertEqual(pw_err["error"]["code"], "ORB_CONTAINER_CHECK_FAILED")
                self.assertIn("simulated daemon timeout", pw_err["error"]["message"])
                self.assertFalse((auth_wipe_fail / ".mega2-scope.json").exists())
                self.assertFalse((auth_wipe_fail / "scope-labels.yml").exists())
                recorded_wipe_calls = [json.loads(ln) for ln in wipe_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertFalse(any("down" in c and "-v" in c for c in recorded_wipe_calls))
                self.assertFalse(any("up" in c for c in recorded_wipe_calls))

            @case()
            def empty_inventory():
                mo_empty_ok = run_seq(root / "ps-empty-ok-dep", mui_yml, mui_cfg, explicit_proj="team-a", occupants=[], ps_fail_count=0)
                self.assertEqual(mo_empty_ok.returncode, 0, mo_empty_ok.stderr)
                self.assertIn("RUSTFS=team-a-rustfs\n", mo_empty_ok.stdout)
                self.assertIn("S3_PUB=http://team-a-rustfs.orb.local:9000\n", mo_empty_ok.stdout)

            # Codex R10 P1-1: Filtered rustfs lookup failure must retry/reconcile full inventory and fail closed rather than switching to mega2-rustfs.
            def register_mode_cases(mode_proj, mode_tpl, mode_cfg, url_key, url_val):
                scoped_cname = f"{mode_proj}-rustfs"
                @case(*(
                    ("transient", 1, 0, [(scoped_cname, mode_proj, "rustfs")]),
                    ("reconcile", 5, 0, [(f"{mode_proj}-mega2", mode_proj, "mega2"), (scoped_cname, mode_proj, "rustfs")]),
                ))
                def filtered_lookup_failure(fail_tag, flt_n, ps_n, occ_rows_flt):
                    dep_flt = root / f"ps-flt-{mode_proj}-{fail_tag}"
                    flt_r1 = run_seq(
                        dep_flt,
                        mode_tpl,
                        mode_cfg,
                        explicit_proj=mode_proj,
                        occupants=occ_rows_flt,
                        ps_fail_count=ps_n,
                        ps_filter_fail_count=flt_n,
                    )
                    self.assertEqual(flt_r1.returncode, 0, flt_r1.stderr)
                    self.assertIn(f"RUSTFS={scoped_cname}\n", flt_r1.stdout)
                    self.assertIn(f"{url_key}={url_val}\n", flt_r1.stdout)
                    self.assertIn(
                        f"# mega2-orb-project: {mode_proj}\n",
                        (dep_flt / "secrets" / mode_proj / "scope-labels.yml").read_text(encoding="utf-8"),
                    )
                    flt_r2 = run_seq(dep_flt, mode_tpl, mode_cfg, explicit_proj=mode_proj)
                    self.assertEqual(flt_r2.returncode, 0, flt_r2.stderr)
                    self.assertIn(f"RUSTFS={scoped_cname}\n", flt_r2.stdout)
                    self.assertIn(f"{url_key}={url_val}\n", flt_r2.stdout)

                @case()
                def both_lookups_fail():
                    dep_flt_both = root / f"ps-flt-{mode_proj}-both-fail"
                    flt_both = run_seq(
                        dep_flt_both,
                        mode_tpl,
                        mode_cfg,
                        explicit_proj=mode_proj,
                        occupants=[(scoped_cname, mode_proj, "rustfs")],
                        ps_fail_count=2,
                        ps_filter_fail_count=2,
                    )
                    self.assertEqual(flt_both.returncode, 2, flt_both.stderr)
                    flt_doc = json.loads(flt_both.stderr.splitlines()[0])["error"]
                    self.assertEqual(flt_doc["code"], "ORB_CONTAINER_CHECK_FAILED")
                    self.assertIn("rustfs lookup failed", flt_doc["message"])
                    self.assertFalse((dep_flt_both / "secrets" / mode_proj / "scope-labels.yml").exists())

                # Codex R11 P1-1: Compose one-off containers (com.docker.compose.oneoff=True) never shadow the regular rustfs container.
                oneoff_cname = f"{mode_proj}-rustfs-run-abc123"
                @case(*(
                    ("oneoff-first", [(oneoff_cname, mode_proj, "rustfs", "True"), (scoped_cname, mode_proj, "rustfs", "False")]),
                    ("regular-first", [(scoped_cname, mode_proj, "rustfs", "False"), (oneoff_cname, mode_proj, "rustfs", "True")]),
                ))
                def oneoff_beside_regular(order_tag, row_pair):
                    for q_tag, flt_fails in (("filtered", 0), ("fallback", 5)):
                        dep_oo = root / f"oneoff-{mode_proj}-{order_tag}-{q_tag}"
                        oo_r1 = run_seq(
                            dep_oo,
                            mode_tpl,
                            mode_cfg,
                            explicit_proj=mode_proj,
                            occupants=row_pair,
                            ps_filter_fail_count=flt_fails,
                        )
                        self.assertEqual(oo_r1.returncode, 0, oo_r1.stderr)
                        self.assertIn(f"RUSTFS={scoped_cname}\n", oo_r1.stdout)
                        self.assertIn(f"{url_key}={url_val}\n", oo_r1.stdout)
                        self.assertIn(
                            f"# mega2-orb-project: {mode_proj}\n",
                            (dep_oo / "secrets" / mode_proj / "scope-labels.yml").read_text(encoding="utf-8"),
                        )
                        oo_r2 = run_seq(dep_oo, mode_tpl, mode_cfg, explicit_proj=mode_proj)
                        self.assertEqual(oo_r2.returncode, 0, oo_r2.stderr)
                        self.assertIn(f"RUSTFS={scoped_cname}\n", oo_r2.stdout)
                        self.assertIn(f"{url_key}={url_val}\n", oo_r2.stdout)

                # Codex R11 P1-1 & R13 P1-1: Ambiguous multiple regular rustfs containers fail closed (fresh AND seeded reruns) rather than picking arbitrarily.
                @case(*(("filtered", 0), ("fallback", 5)))
                def ambiguous_regular_containers(amb_tag, flt_fails):
                    dep_amb = root / f"ambig-rf-{mode_proj}-{amb_tag}"
                    amb_r = run_seq(
                        dep_amb,
                        mode_tpl,
                        mode_cfg,
                        explicit_proj=mode_proj,
                        occupants=[(scoped_cname, mode_proj, "rustfs", "False"), ("extra-rustfs", mode_proj, "rustfs", "False")],
                        ps_filter_fail_count=flt_fails,
                    )
                    self.assertEqual(amb_r.returncode, 2, amb_r.stderr)
                    amb_doc = json.loads(amb_r.stderr.splitlines()[0])["error"]
                    self.assertEqual(amb_doc["code"], "ORB_CONTAINER_CHECK_FAILED")
                    self.assertIn("ambiguous", amb_doc["message"])
                    self.assertIn("remove the stale container(s)", amb_doc["message"])
                    self.assertFalse((dep_amb / "secrets" / mode_proj / "scope-labels.yml").exists())

                    for pair_tag, amb_pair in (
                        ("alias", [(scoped_cname, mode_proj, "rustfs", "False"), (scoped_cname.upper(), mode_proj, "rustfs", "False")]),
                        ("recreate", [(scoped_cname, mode_proj, "rustfs", "False"), (f"0123456789ab_{scoped_cname}", mode_proj, "rustfs", "False")]),
                    ):
                        dep_seed_r = root / f"ambig-seed-{mode_proj}-{amb_tag}-{pair_tag}"
                        r_init = run_seq(dep_seed_r, mode_tpl, mode_cfg, explicit_proj=mode_proj)
                        self.assertEqual(r_init.returncode, 0, r_init.stderr)
                        lbl_file = dep_seed_r / "secrets" / mode_proj / "scope-labels.yml"
                        saved_bytes = lbl_file.read_bytes()
                        r_amb = run_seq(
                            dep_seed_r,
                            mode_tpl,
                            mode_cfg,
                            explicit_proj=mode_proj,
                            occupants=amb_pair,
                            ps_filter_fail_count=flt_fails,
                        )
                        self.assertEqual(r_amb.returncode, 2, r_amb.stderr)
                        r_amb_doc = json.loads(r_amb.stderr.splitlines()[0])["error"]
                        self.assertEqual(r_amb_doc["code"], "ORB_CONTAINER_CHECK_FAILED")
                        self.assertIn("ambiguous", r_amb_doc["message"].lower())
                        self.assertEqual(lbl_file.read_bytes(), saved_bytes)
                        r_ctrl = run_seq(
                            dep_seed_r,
                            mode_tpl,
                            mode_cfg,
                            explicit_proj=mode_proj,
                            occupants=[(scoped_cname, mode_proj, "rustfs", "False")],
                            ps_filter_fail_count=flt_fails,
                        )
                        self.assertEqual(r_ctrl.returncode, 0, r_ctrl.stderr)
                        self.assertIn(f"RUSTFS={scoped_cname}\n", r_ctrl.stdout)

                # Codex R11 P1-1 & R12 P1-1: Occupant collision check rejects BOTH foreign AND same-project exact/alias one-off containers (even on VOLUME_ACTION=wipe).
                @case(*(
                    ("foreign", scoped_cname, "other-proj", False),
                    ("same-proj-legacy", "mega2-rustfs", mode_proj, False),
                    ("same-proj-legacy-alias", "Mega2-RustFS", mode_proj, False),
                    ("same-proj-iso", scoped_cname, mode_proj, True),
                    ("same-proj-iso-alias", scoped_cname.upper(), mode_proj, True),
                ))
                def oneoff_occupant_collision(occ_tag, occ_name, occ_proj_lbl, seed_isolated):
                    dep_oo_col = root / f"oneoff-col-{mode_proj}-{occ_tag}"
                    if seed_isolated:
                        oo_seed = run_seq(dep_oo_col, mode_tpl, mode_cfg, explicit_proj=mode_proj)
                        self.assertEqual(oo_seed.returncode, 0, oo_seed.stderr)
                    oo_col = run_seq(
                        dep_oo_col,
                        mode_tpl,
                        mode_cfg,
                        explicit_proj=mode_proj,
                        occupants=[(occ_name, occ_proj_lbl, "rustfs", "True")],
                    )
                    self.assertEqual(oo_col.returncode, 2, oo_col.stderr)
                    oo_err = json.loads(oo_col.stderr.splitlines()[0])["error"]
                    self.assertEqual(oo_err["code"], "ORB_CONTAINER_CONFLICT")
                    self.assertIn("one-off", oo_err["message"])
                    if not seed_isolated:
                        self.assertFalse((dep_oo_col / "secrets" / mode_proj / "scope-labels.yml").exists())

                # Codex R12 P2-1 & Claude R11 P2-1: Volume-only legacy install fails closed on both diagnostic and silent Docker state probe errors, then preserves legacy mega2-rustfs when healthy.
                @case(*(
                    ("ps-aq-fail", "ps -aq state lookup failed", {"retained_volumes": [f"{mode_proj}_mega2-postgres"], "state_ps_fail_after": 3}),
                    ("ps-aq-silent", "exit 24", {"retained_volumes": [f"{mode_proj}_mega2-postgres"], "state_ps_fail_after": 3, "state_silent_fail": True}),
                    ("vol-ls-flt-fail", "volume ls filtered lookup failed", {"retained_volumes": [f"{mode_proj}_mega2-postgres"], "state_vol_ls_fail_after": 3}),
                    ("vol-ls-flt-silent", "exit 24", {"retained_volumes": [f"{mode_proj}_mega2-postgres"], "state_vol_ls_fail_after": 3, "state_silent_fail": True}),
                    ("vol-ls-unflt-fail", "volume ls lookup failed", {"unlabeled_volumes": [f"{mode_proj}_mega2-postgres"], "state_vol_ls_unfiltered_fail": True}),
                    ("vol-ls-unflt-silent", "exit 24", {"unlabeled_volumes": [f"{mode_proj}_mega2-postgres"], "state_vol_ls_unfiltered_fail": True, "state_silent_fail": True}),
                ))
                def volume_only_state_probe_failure(probe_tag, expected_hint, probe_kw):
                    dep_st = root / f"state-fail-{mode_proj}-{probe_tag}"
                    st_fail = run_seq(
                        dep_st,
                        mode_tpl,
                        mode_cfg,
                        explicit_proj=mode_proj,
                        **probe_kw,
                    )
                    self.assertEqual(st_fail.returncode, 2, st_fail.stderr)
                    st_doc = json.loads(st_fail.stderr.splitlines()[0])["error"]
                    self.assertEqual(st_doc["code"], "ORB_CONTAINER_CHECK_FAILED")
                    self.assertIn(expected_hint, st_doc["message"])
                    self.assertFalse((dep_st / "secrets" / mode_proj / "scope-labels.yml").exists())

                    vol_kw = (
                        {"unlabeled_volumes": [f"{mode_proj}_mega2-postgres"]}
                        if "unflt" in probe_tag
                        else {"retained_volumes": [f"{mode_proj}_mega2-postgres"]}
                    )
                    st_ok = run_seq(
                        dep_st,
                        mode_tpl,
                        mode_cfg,
                        explicit_proj=mode_proj,
                        **vol_kw,
                    )
                    self.assertEqual(st_ok.returncode, 0, st_ok.stderr)
                    self.assertIn("RUSTFS=mega2-rustfs\n", st_ok.stdout)
                    self.assertIn(
                        "# mega2-orb-project: mega2\n",
                        (dep_st / "secrets" / mode_proj / "scope-labels.yml").read_text(encoding="utf-8"),
                    )

            for mode_row in (
                ("mega2-macos", sto_yml, sto_cfg, "S3_EP", "http://mega2-macos-rustfs.orb.local:9000"),
                ("mega2-megaui-macos", mui_yml, mui_cfg, "S3_UI_PUB", "http://mega2-megaui-macos-rustfs.orb.local:9000/mega2"),
            ):
                register_mode_cases(*mode_row)

            # Codex R12 P1-1: apply_stack with VOLUME_ACTION=wipe stops before stamp/down -v on same-project one-off occupants (exact & mixed-case), while regular same-project rustfs passes preflight and run_seq returns 0.
            @case(*(
                ("same-oneoff", "team-a-rustfs", "True", 2),
                ("same-oneoff-alias", "Team-A-RustFS", "True", 2),
                ("same-regular", "team-a-rustfs", "False", 0),
            ))
            def wipe_with_oneoff_occupant(w_tag, w_cname, w_oneoff, exp_rc):
                dep_oo_w = root / f"wipe-oneoff-{w_tag}"
                auth_oo_w = dep_oo_w / "secrets" / "team-a"
                w_log = make_docker(mui_cfg, occupants=[(w_cname, "team-a", "rustfs", w_oneoff)])
                fake_bin = w_log.parent
                proc_oo_w = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; dl_ensure_modules; tui_init; '
                        'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=team-a; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                        'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                        'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=megaui; ACCESS=local; '
                        'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                        'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                        'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                        'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; DOWNLOADED_COMPOSE=0; '
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; ' + _APPLY_BOUNDARY + 'apply_stack',
                        "bash",
                        str(SCRIPT),
                        str(dep_oo_w),
                        str(auth_oo_w),
                        str(mui_yml),
                        str(root),
                        str(wipe_cfg_json),
                    ],
                    env=_clean_env(
                        HOME=str(root / "home"),
                        MEGA2_DEPLOY_DIR=str(dep_oo_w),
                        TMPDIR=str(tmp_work),
                        PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    ),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                recorded_oo_w = [json.loads(ln) for ln in w_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if exp_rc == 2:
                    self.assertEqual(proc_oo_w.returncode, 2, proc_oo_w.stderr)
                    w_err = json.loads(proc_oo_w.stderr.splitlines()[0])["error"]
                    self.assertEqual(w_err["code"], "ORB_CONTAINER_CONFLICT")
                    self.assertIn("one-off", w_err["message"])
                    self.assertFalse((auth_oo_w / "scope-labels.yml").exists())
                    self.assertFalse(any("down" in c and "-v" in c for c in recorded_oo_w))
                    self.assertFalse(any("up" in c for c in recorded_oo_w))
                else:
                    self.assertNotIn("ORB_CONTAINER_CONFLICT", proc_oo_w.stderr)
                    self.assertIn("team-a-rustfs", (auth_oo_w / "scope-labels.yml").read_text(encoding="utf-8"))
                    self.assertTrue(any("down" in c and "-v" in c for c in recorded_oo_w))
                    reg_seq = run_seq(
                        root / "seq-same-regular",
                        mui_yml,
                        mui_cfg,
                        explicit_proj="team-a",
                        occupants=[(w_cname, "team-a", "rustfs", "False")],
                    )
                    self.assertEqual(reg_seq.returncode, 0, reg_seq.stderr)
                    self.assertIn("RUSTFS=team-a-rustfs\n", reg_seq.stdout)

            # Codex R13 P1-1: Seeded rerun with VOLUME_ACTION=wipe fails closed before stamp/down -v on ambiguous regular alias/recreate pairs and one-off alias alongside regular target.
            @case(*(
                ("seeded-alias-ambig", [("team-a-rustfs", "team-a", "rustfs", "False"), ("Team-A-RustFS", "team-a", "rustfs", "False")], 2, "ORB_CONTAINER_CHECK_FAILED"),
                ("seeded-recreate-ambig", [("team-a-rustfs", "team-a", "rustfs", "False"), ("0123456789ab_team-a-rustfs", "team-a", "rustfs", "False")], 2, "ORB_CONTAINER_CHECK_FAILED"),
                ("seeded-regular-plus-oneoff-alias", [("team-a-rustfs", "team-a", "rustfs", "False"), ("Team-A-RustFS", "team-a", "rustfs", "True")], 2, "ORB_CONTAINER_CONFLICT"),
                ("seeded-single-regular", [("team-a-rustfs", "team-a", "rustfs", "False")], 0, ""),
            ))
            def seeded_wipe(s_tag, s_occ, exp_rc, exp_code):
                dep_s_w = root / f"wipe-{s_tag}"
                seed_ok = run_seq(dep_s_w, mui_yml, mui_cfg, explicit_proj="team-a")
                self.assertEqual(seed_ok.returncode, 0, seed_ok.stderr)
                auth_s_w = dep_s_w / "secrets" / "team-a"
                saved_s_bytes = (auth_s_w / "scope-labels.yml").read_bytes()
                s_log = make_docker(mui_cfg, occupants=s_occ)
                fake_bin = s_log.parent
                proc_s_w = subprocess.run(
                    [
                        _bash(),
                        "-c",
                        'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; dl_ensure_modules; tui_init; '
                        'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=team-a; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                        'OVERRIDE_FILE="$3/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                        'cp "$6" "$TMP_DIR/config.json"; PLATFORM=macos; HOST_OS=macos; MODE=megaui; ACCESS=local; '
                        'RECREATE=0; VOLUME_ACTION=wipe; ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                        'BIND_IP=""; DOMAIN=""; DEPLOY_PULL_POLICY=never; IMAGE_MEGA2=genedna/mega2:latest; PORT_MEGA2=8000; ADMIN_LIST=mega2; '
                        'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                        'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; SSH_ENABLED=false; PORT_SSH=""; DOWNLOADED_COMPOSE=0; '
                        'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; ' + _APPLY_BOUNDARY + 'apply_stack',
                        "bash",
                        str(SCRIPT),
                        str(dep_s_w),
                        str(auth_s_w),
                        str(mui_yml),
                        str(root),
                        str(wipe_cfg_json),
                    ],
                    env=_clean_env(
                        HOME=str(root / "home"),
                        MEGA2_DEPLOY_DIR=str(dep_s_w),
                        TMPDIR=str(tmp_work),
                        PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                    ),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                rec_s_w = [json.loads(ln) for ln in s_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if exp_rc == 2:
                    self.assertEqual(proc_s_w.returncode, 2, proc_s_w.stderr)
                    s_err = json.loads(proc_s_w.stderr.splitlines()[0])["error"]
                    self.assertEqual(s_err["code"], exp_code)
                    self.assertEqual((auth_s_w / "scope-labels.yml").read_bytes(), saved_s_bytes)
                    self.assertFalse(any("down" in c for c in rec_s_w))
                    self.assertFalse(any("up" in c for c in rec_s_w))
                else:
                    self.assertNotIn("ORB_CONTAINER_CHECK_FAILED", proc_s_w.stderr)
                    self.assertNotIn("ORB_CONTAINER_CONFLICT", proc_s_w.stderr)
                    self.assertTrue(any("down" in c and "-v" in c for c in rec_s_w))
                    s_ctrl = run_seq(
                        dep_s_w,
                        mui_yml,
                        mui_cfg,
                        explicit_proj="team-a",
                        occupants=s_occ,
                    )
                    self.assertEqual(s_ctrl.returncode, 0, s_ctrl.stderr)
                    self.assertIn("RUSTFS=team-a-rustfs\n", s_ctrl.stdout)

            # Codex R12 P2-1 & Claude R11 P2-1 sibling variant: explicit mega2 beside volume-only legacy mega2-macos fails closed during diagnostic and silent sibling probe outages, then detects conflict cleanly.
            @case(*(
                ("sib-ps-aq-fail", {"state_ps_fail_after": 1, "state_fail_proj": "mega2-macos"}),
                ("sib-ps-aq-silent", {"state_ps_fail_after": 1, "state_fail_proj": "mega2-macos", "state_silent_fail": True}),
                ("sib-vol-ls-fail", {"state_vol_ls_fail_after": 1, "state_fail_proj": "mega2-macos"}),
                ("sib-vol-ls-silent", {"state_vol_ls_fail_after": 1, "state_fail_proj": "mega2-macos", "state_silent_fail": True}),
                ("sib-vol-unflt-fail", {"state_vol_ls_unfiltered_fail": True}),
                ("sib-vol-unflt-silent", {"state_vol_ls_unfiltered_fail": True, "state_silent_fail": True}),
            ))
            def sibling_probe_outage(sib_tag, sib_kw):
                dep_sib_fail = root / f"state-fail-{sib_tag}"
                vol_kw = (
                    {"unlabeled_volumes": ["mega2-macos_mega2-postgres"]}
                    if "unflt" in sib_tag
                    else {"retained_volumes": ["mega2-macos_mega2-postgres"]}
                )
                sib_outage = run_seq(
                    dep_sib_fail,
                    mui_yml,
                    mui_cfg,
                    explicit_proj="mega2",
                    **vol_kw,
                    **sib_kw,
                )
                self.assertEqual(sib_outage.returncode, 2, sib_outage.stderr)
                self.assertEqual(json.loads(sib_outage.stderr.splitlines()[0])["error"]["code"], "ORB_CONTAINER_CHECK_FAILED")
                self.assertFalse((dep_sib_fail / "secrets" / "mega2" / "scope-labels.yml").exists())
                sib_conflict = run_seq(
                    dep_sib_fail,
                    mui_yml,
                    mui_cfg,
                    explicit_proj="mega2",
                    **vol_kw,
                )
                self.assertEqual(sib_conflict.returncode, 2, sib_conflict.stderr)
                self.assertEqual(json.loads(sib_conflict.stderr.splitlines()[0])["error"]["code"], "ORB_CONTAINER_CONFLICT")

            # Automatic selection with existing containers and persistent listing failures fails closed during preparation.

            @case()
            def automatic_selection_listing_failure():
                dep_auto_fail = root / "ps-auto-select-fail"
                auto_fail = run_seq(
                    dep_auto_fail,
                    mui_yml,
                    mui_cfg,
                    occupants=[("team-a-RustFS", "", "")],
                    ps_fail_count=5,
                    ps_filter_fail_count=5,
                )
                self.assertEqual(auto_fail.returncode, 2, auto_fail.stderr)
                self.assertEqual(json.loads(auto_fail.stderr.splitlines()[0])["error"]["code"], "ORB_CONTAINER_CHECK_FAILED")
                self.assertFalse((dep_auto_fail / "secrets" / "mega2" / "scope-labels.yml").exists())
                self.assertFalse((dep_auto_fail / "secrets" / "mega2-megaui-macos" / "scope-labels.yml").exists())

            # Codex R5 P2-1: Mixed-case Mega2-RustFS saved legacy claim auto-isolates second mode in both orders.

            @case()
            def mixed_case_legacy_storage_first():
                leg_case_sto = _macos_storage_fixture()
                leg_case_sto["services"]["rustfs"]["container_name"] = "Mega2-RustFS"
                leg_case_sto["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"] = "http://Mega2-RustFS.orb.local:9000"
                dep_lc1 = root / "legacy-case-sto-first"
                sec_lc1 = dep_lc1 / "secrets" / "mega2-macos"
                sec_lc1.mkdir(parents=True, mode=0o700)
                (sec_lc1 / "deploy-local.compose.yml").write_text("services:\n  mega2:\n    environment:\n      MEGA_OCI__ENABLED: \"true\"\n", encoding="utf-8")
                lc1 = run_seq(dep_lc1, sto_yml, leg_case_sto)
                self.assertEqual(lc1.returncode, 0, lc1.stderr)
                self.assertIn("RUSTFS=Mega2-RustFS\n", lc1.stdout)
                lc2 = run_seq(dep_lc1, mui_yml, mui_cfg)
                self.assertEqual(lc2.returncode, 0, lc2.stderr)
                self.assertIn("PROJECT=mega2-megaui-macos\n", lc2.stdout)
                self.assertIn("SOURCE=mode-isolated\n", lc2.stdout)
                self.assertIn("RUSTFS=mega2-megaui-macos-rustfs\n", lc2.stdout)
                lc_exp_conflict = run_seq(dep_lc1, mui_yml, mui_cfg, explicit_proj="mega2")
                self.assertEqual(lc_exp_conflict.returncode, 2, lc_exp_conflict.stderr)
                self.assertIn("ORB_CONTAINER_CONFLICT", lc_exp_conflict.stderr)

            @case()
            def mixed_case_legacy_megaui_first():
                leg_case_mui = _macos_megaui_fixture()
                leg_case_mui["services"]["rustfs"]["container_name"] = "Mega2-RustFS"
                leg_case_mui["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://Mega2-RustFS.orb.local:9000"
                leg_case_mui["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://Mega2-RustFS.orb.local:9000/mega2"
                dep_lc2 = root / "legacy-case-mui-first"
                sec_lc2 = dep_lc2 / "secrets" / "mega2-megaui-macos"
                sec_lc2.mkdir(parents=True, mode=0o700)
                (sec_lc2 / "deploy-local.compose.yml").write_text("services:\n  megaui-next:\n    environment:\n      MEGA2_LEGACY: \"1\"\n", encoding="utf-8")
                lm1 = run_seq(dep_lc2, mui_yml, leg_case_mui)
                self.assertEqual(lm1.returncode, 0, lm1.stderr)
                self.assertIn("RUSTFS=Mega2-RustFS\n", lm1.stdout)
                lm2 = run_seq(dep_lc2, sto_yml, sto_cfg)
                self.assertEqual(lm2.returncode, 0, lm2.stderr)
                self.assertIn("PROJECT=mega2-macos\n", lm2.stdout)
                self.assertIn("SOURCE=mode-isolated\n", lm2.stdout)
                self.assertIn("RUSTFS=mega2-macos-rustfs\n", lm2.stdout)

            # Codex R5 P2-2: ORB_CONTAINER_CONFLICT emits valid JSON even when DEPLOY_DIR contains quotes and backslashes.

            @case()
            def conflict_json_escaping():
                dep_json_esc = root / 'case"3\\sub'
                je1 = run_seq(dep_json_esc, sto_yml, mixed_sto)
                self.assertEqual(je1.returncode, 0, je1.stderr)
                je2 = run_seq(dep_json_esc, mui_yml, mui_cfg, explicit_proj="my")
                self.assertEqual(je2.returncode, 2, je2.stderr)
                je_doc = json.loads(je2.stderr.splitlines()[0])
                self.assertEqual(je_doc["error"]["code"], "ORB_CONTAINER_CONFLICT")
                self.assertIn(str(dep_json_esc), je_doc["error"]["message"])

            # Codex R6 P1-1: Valid custom container_name "NONE" must not collide with absent-rustfs sentinel.

            @case()
            def custom_name_none():
                sto_none_cfg = _macos_storage_fixture()
                sto_none_cfg["services"]["rustfs"]["container_name"] = "NONE"
                sto_none_cfg["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"] = "http://NONE.orb.local:9000"
                mui_none_cfg = _macos_megaui_fixture()
                mui_none_cfg["services"]["rustfs"]["container_name"] = "NONE"
                mui_none_cfg["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://NONE.orb.local:9000"
                mui_none_cfg["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://NONE.orb.local:9000/mega2"
                mui_low_none_cfg = _macos_megaui_fixture()
                mui_low_none_cfg["services"]["rustfs"]["container_name"] = "none"
                mui_low_none_cfg["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "http://none.orb.local:9000"
                mui_low_none_cfg["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "http://none.orb.local:9000/mega2"

                dep_none = root / "seq-custom-none"
                sec_none = dep_none / "secrets" / "mega2-macos"
                sec_none.mkdir(parents=True, mode=0o700)
                (sec_none / "deploy-local.compose.yml").write_text(
                    "services:\n  mega2:\n    environment:\n      MEGA_OCI__ENABLED: \"true\"\n",
                    encoding="utf-8",
                )
                n1 = run_seq(dep_none, sto_yml, sto_none_cfg)
                self.assertEqual(n1.returncode, 0, n1.stderr)
                self.assertIn("PROJECT=mega2-macos\n", n1.stdout)
                self.assertIn("RUSTFS=NONE\n", n1.stdout)
                self.assertIn("S3_EP=http://NONE.orb.local:9000\n", n1.stdout)
                n2 = run_seq(dep_none, sto_yml, sto_none_cfg)
                self.assertEqual(n2.returncode, 0, n2.stderr)
                self.assertIn("RUSTFS=NONE\n", n2.stdout)
                self.assertIn("S3_EP=http://NONE.orb.local:9000\n", n2.stdout)
                n_exp = run_seq(dep_none, sto_yml, sto_none_cfg, explicit_proj="mega2-macos")
                self.assertEqual(n_exp.returncode, 0, n_exp.stderr)
                self.assertIn("PROJECT=mega2-macos\n", n_exp.stdout)
                self.assertIn("RUSTFS=NONE\n", n_exp.stdout)
                self.assertIn("S3_EP=http://NONE.orb.local:9000\n", n_exp.stdout)
                for sibling_cfg in (mui_none_cfg, mui_low_none_cfg):
                    n_conf = run_seq(dep_none, mui_yml, sibling_cfg, explicit_proj="mega2")
                    self.assertEqual(n_conf.returncode, 2, n_conf.stderr)
                    self.assertEqual(json.loads(n_conf.stderr.splitlines()[0])["error"]["code"], "ORB_CONTAINER_CONFLICT")
                    n_auto_refuse = run_seq(dep_none, mui_yml, sibling_cfg)
                    self.assertEqual(n_auto_refuse.returncode, 2, n_auto_refuse.stderr)
                    self.assertEqual(json.loads(n_auto_refuse.stderr.splitlines()[0])["error"]["code"], "ORB_CONTAINER_CONFLICT")
                n_exp_iso = run_seq(dep_none, mui_yml, mui_none_cfg, explicit_proj="mega2-megaui-macos")
                self.assertEqual(n_exp_iso.returncode, 0, n_exp_iso.stderr)
                self.assertIn("PROJECT=mega2-megaui-macos\n", n_exp_iso.stdout)
                self.assertIn("RUSTFS=mega2-megaui-macos-rustfs\n", n_exp_iso.stdout)
                self.assertIn("S3_PUB=http://mega2-megaui-macos-rustfs.orb.local:9000\n", n_exp_iso.stdout)

            # Genuinely RustFS-free recorded scope-labels.yml never blocks a separate project on mega2-rustfs.

            @case()
            def rustfs_free_record():
                dep_no_rustfs = root / "seq-rustfs-free"
                sec_no_rustfs = dep_no_rustfs / "secrets" / "mega2-macos"
                sec_no_rustfs.mkdir(parents=True, mode=0o700)
                (sec_no_rustfs / "scope-labels.yml").write_text(
                    'services:\n  mega2:\n    container_name: "mega2-macos-mega2"\n',
                    encoding="utf-8",
                )
                nr_ok = run_seq(dep_no_rustfs, mui_yml, mui_cfg, explicit_proj="mega2")
                self.assertEqual(nr_ok.returncode, 0, nr_ok.stderr)
                self.assertIn("PROJECT=mega2\n", nr_ok.stdout)
                self.assertIn("RUSTFS=mega2-rustfs\n", nr_ok.stdout)

            # Codex R6 P2-1 & Codex R7 P1-1/P2-1: Equal-name legacy HTTPS preservation, custom-name retirement,
            # retained-volume controls, and qualified stock-name recovery guidance.
            # Codex R7 P1-1: Legacy install whose custom container_name happens to equal {PROJECT}-rustfs preserves custom HTTPS URLs.
            eq_sto_cfg = _macos_storage_fixture()
            eq_sto_cfg["services"]["rustfs"]["container_name"] = "mega2-macos-rustfs"
            eq_sto_cfg["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"] = "https://mega2-macos-rustfs.orb.local"

            @case()
            def equal_name_legacy_storage():
                dep_eq_sto = root / "seq-equal-name-legacy-sto"
                sec_eq_sto = dep_eq_sto / "secrets" / "mega2-macos"
                sec_eq_sto.mkdir(parents=True, mode=0o700)
                (sec_eq_sto / "deploy-local.compose.yml").write_text(
                    "services:\n  mega2:\n    environment:\n      MEGA_OCI__ENABLED: \"true\"\n",
                    encoding="utf-8",
                )
                for eq_explicit in ("", "", "mega2-macos"):
                    eq_r = run_seq(dep_eq_sto, sto_yml, eq_sto_cfg, explicit_proj=eq_explicit)
                    self.assertEqual(eq_r.returncode, 0, eq_r.stderr)
                    self.assertIn("PROJECT=mega2-macos\n", eq_r.stdout)
                    self.assertIn("RUSTFS=mega2-macos-rustfs\n", eq_r.stdout)
                    self.assertIn("S3_EP=https://mega2-macos-rustfs.orb.local\n", eq_r.stdout)

            eq_mui_cfg = _macos_megaui_fixture()
            eq_mui_cfg["services"]["rustfs"]["container_name"] = "mega2-megaui-macos-rustfs"
            eq_mui_cfg["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = "https://mega2-megaui-macos-rustfs.orb.local"
            eq_mui_cfg["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = "https://mega2-megaui-macos-rustfs.orb.local/mega2"

            @case()
            def equal_name_legacy_megaui():
                dep_eq_mui = root / "seq-equal-name-legacy-mui"
                sec_eq_mui = dep_eq_mui / "secrets" / "mega2-megaui-macos"
                sec_eq_mui.mkdir(parents=True, mode=0o700)
                (sec_eq_mui / "deploy-local.compose.yml").write_text(
                    "services:\n  megaui-next:\n    environment:\n      MEGA2_LEGACY: \"1\"\n",
                    encoding="utf-8",
                )
                for eq_explicit in ("", "", "mega2-megaui-macos"):
                    eq_m = run_seq(dep_eq_mui, mui_yml, eq_mui_cfg, explicit_proj=eq_explicit)
                    self.assertEqual(eq_m.returncode, 0, eq_m.stderr)
                    self.assertIn("PROJECT=mega2-megaui-macos\n", eq_m.stdout)
                    self.assertIn("RUSTFS=mega2-megaui-macos-rustfs\n", eq_m.stdout)
                    self.assertIn("S3_PUB=https://mega2-megaui-macos-rustfs.orb.local\n", eq_m.stdout)
                    self.assertIn("S3_UI_PUB=https://mega2-megaui-macos-rustfs.orb.local/mega2\n", eq_m.stdout)

            # Isolated control: fresh explicit mega2-megaui-macos (no legacy provenance) still rewrites HTTPS custom URL to http://...:9000.

            @case()
            def isolated_equal_name_control():
                dep_iso_ctrl = root / "seq-isolated-equal-name-ctrl"
                for iso_pass in (1, 2):
                    ic_r = run_seq(dep_iso_ctrl, mui_yml, eq_mui_cfg, explicit_proj="mega2-megaui-macos")
                    self.assertEqual(ic_r.returncode, 0, f"pass {iso_pass}: {ic_r.stderr}")
                    self.assertIn("PROJECT=mega2-megaui-macos\n", ic_r.stdout)
                    self.assertIn("RUSTFS=mega2-megaui-macos-rustfs\n", ic_r.stdout)
                    self.assertIn("S3_PUB=http://mega2-megaui-macos-rustfs.orb.local:9000\n", ic_r.stdout)
                    self.assertIn("S3_UI_PUB=http://mega2-megaui-macos-rustfs.orb.local:9000/mega2\n", ic_r.stdout)

            # Codex R8 P1-1: Pre-DL-06 and CARD_BASE (no container_name in scope-labels.yml) upgrades WITH live
            # {PROJECT}-rustfs container still preserve custom HTTPS URLs and persist # mega2-orb-project: mega2.
            def register_live_upgrade_cases(live_tag, seed_card_base_labels):
                @case(*(
                    (
                        "mega2-macos",
                        sto_yml,
                        eq_sto_cfg,
                        "services:\n  mega2:\n    environment:\n      MEGA_OCI__ENABLED: \"true\"\n",
                        ("RUSTFS=mega2-macos-rustfs\n", "S3_EP=https://mega2-macos-rustfs.orb.local\n"),
                    ),
                    (
                        "mega2-megaui-macos",
                        mui_yml,
                        eq_mui_cfg,
                        "services:\n  megaui-next:\n    environment:\n      MEGA2_LEGACY: \"1\"\n",
                        (
                            "RUSTFS=mega2-megaui-macos-rustfs\n",
                            "S3_PUB=https://mega2-megaui-macos-rustfs.orb.local\n",
                            "S3_UI_PUB=https://mega2-megaui-macos-rustfs.orb.local/mega2\n",
                        ),
                    ),
                ))
                def live_equal_name_upgrade(mode_name, tpl_p, cfg_obj, ov_txt, exp_lines):
                    for upgrade_mode in ("auto", "explicit"):
                        dep_live_eq = root / f"seq-{live_tag}-{mode_name}-{upgrade_mode}"
                        sec_live_eq = dep_live_eq / "secrets" / mode_name
                        sec_live_eq.mkdir(parents=True, mode=0o700)
                        (sec_live_eq / "deploy-local.compose.yml").write_text(ov_txt, encoding="utf-8")
                        if seed_card_base_labels:
                            base_lbl_txt = compose_gen.emit_model(
                                {
                                    "services": {
                                        "rustfs": {
                                            "labels": {
                                                "com.mega2.project": mode_name,
                                                "com.mega2.authority_root": str(sec_live_eq.resolve()),
                                            }
                                        }
                                    },
                                    "networks": {},
                                    "volumes": {},
                                }
                            )
                            (sec_live_eq / "scope-labels.yml").write_text(base_lbl_txt, encoding="utf-8")
                        first_exp = mode_name if upgrade_mode == "explicit" else ""
                        r_up1 = run_seq(
                            dep_live_eq,
                            tpl_p,
                            cfg_obj,
                            explicit_proj=first_exp,
                            occupants=[(f"{mode_name}-rustfs", mode_name, "rustfs")],
                        )
                        self.assertEqual(r_up1.returncode, 0, r_up1.stderr)
                        self.assertIn(f"PROJECT={mode_name}\n", r_up1.stdout)
                        for line_chk in exp_lines:
                            self.assertIn(line_chk, r_up1.stdout)
                        self.assertIn("# mega2-orb-project: mega2\n", (sec_live_eq / "scope-labels.yml").read_text(encoding="utf-8"))
                        for rerun_exp in ("", mode_name):
                            r_up2 = run_seq(dep_live_eq, tpl_p, cfg_obj, explicit_proj=rerun_exp)
                            self.assertEqual(r_up2.returncode, 0, r_up2.stderr)
                            self.assertIn(f"PROJECT={mode_name}\n", r_up2.stdout)
                            for line_chk in exp_lines:
                                self.assertIn(line_chk, r_up2.stdout)

            for live_row in (("live-pre-dl06", False), ("live-card-base", True)):
                register_live_upgrade_cases(*live_row)

            # Control for Codex R8 P1-1: live mega2-macos-rustfs with stock sto_cfg stays isolated on port 9000.

            @case()
            def live_stock_isolation_control():
                dep_live_stock_ctrl = root / "seq-live-stock-iso-ctrl"
                r_stock_ctrl = run_seq(
                    dep_live_stock_ctrl,
                    sto_yml,
                    sto_cfg,
                    explicit_proj="mega2-macos",
                    occupants=[("mega2-macos-rustfs", "mega2-macos", "rustfs")],
                )
                self.assertEqual(r_stock_ctrl.returncode, 0, r_stock_ctrl.stderr)
                self.assertIn("PROJECT=mega2-macos\n", r_stock_ctrl.stdout)
                self.assertIn("RUSTFS=mega2-macos-rustfs\n", r_stock_ctrl.stdout)
                self.assertIn("S3_EP=http://mega2-macos-rustfs.orb.local:9000\n", r_stock_ctrl.stdout)
                self.assertIn("# mega2-orb-project: mega2-macos\n", (dep_live_stock_ctrl / "secrets" / "mega2-macos" / "scope-labels.yml").read_text(encoding="utf-8"))

            # Codex R8 P2-1: Blank # mega2-orb-project: header on isolated install never downgrades to default mega2.
            @case(*(("stock", sto_cfg), ("custom-https", eq_sto_cfg)))
            def blank_orb_header(blank_tag, blank_cfg):
                dep_blank = root / f"seq-blank-orb-hdr-{blank_tag}"
                b1 = run_seq(dep_blank, sto_yml, blank_cfg, explicit_proj="mega2-macos")
                self.assertEqual(b1.returncode, 0, b1.stderr)
                self.assertIn("RUSTFS=mega2-macos-rustfs\n", b1.stdout)
                self.assertIn("S3_EP=http://mega2-macos-rustfs.orb.local:9000\n", b1.stdout)
                lbl_p = dep_blank / "secrets" / "mega2-macos" / "scope-labels.yml"
                lbl_txt_b = lbl_p.read_text(encoding="utf-8")
                self.assertIn("# mega2-orb-project: mega2-macos\n", lbl_txt_b)
                lbl_p.write_text(lbl_txt_b.replace("# mega2-orb-project: mega2-macos", "# mega2-orb-project:"), encoding="utf-8")
                self.assertEqual(compose_gen.recorded_orb_project(lbl_p.parent), "")
                b2 = run_seq(dep_blank, sto_yml, blank_cfg, explicit_proj="mega2-macos")
                self.assertEqual(b2.returncode, 0, b2.stderr)
                self.assertIn("PROJECT=mega2-macos\n", b2.stdout)
                self.assertIn("RUSTFS=mega2-macos-rustfs\n", b2.stdout)
                self.assertIn("S3_EP=http://mega2-macos-rustfs.orb.local:9000\n", b2.stdout)
                self.assertIn("# mega2-orb-project: mega2-macos\n", lbl_p.read_text(encoding="utf-8"))

            # Codex R7 P2-1: Retired custom recorded claim instructs distinct-project first and archiving scope-labels.yml without volume removal.
            @case(*(("NONE", "none"), ("my-rustfs", "my"), ("case-rustfs", "case")))
            def retired_custom_claim(custom_name, custom_tag):
                c_sto = _macos_storage_fixture()
                c_sto["services"]["rustfs"]["container_name"] = custom_name
                c_sto["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"] = f"http://{custom_name}.orb.local:9000"
                c_mui = _macos_megaui_fixture()
                c_mui["services"]["rustfs"]["container_name"] = custom_name
                c_mui["services"]["mega2"]["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = f"http://{custom_name}.orb.local:9000"
                c_mui["services"]["megaui-next"]["environment"]["S3_PUBLIC_URL"] = f"http://{custom_name}.orb.local:9000/mega2"
                dep_c_ret = root / f"seq-custom-retire-{custom_tag}"
                sec_c_ret = dep_c_ret / "secrets" / "mega2-macos"
                sec_c_ret.mkdir(parents=True, mode=0o700)
                (sec_c_ret / "deploy-local.compose.yml").write_text(
                    "services:\n  mega2:\n    environment:\n      MEGA_OCI__ENABLED: \"true\"\n",
                    encoding="utf-8",
                )
                c_a = run_seq(dep_c_ret, sto_yml, c_sto)
                self.assertEqual(c_a.returncode, 0, c_a.stderr)
                c_blk = run_seq(dep_c_ret, mui_yml, c_mui, explicit_proj="mega2")
                self.assertEqual(c_blk.returncode, 2, c_blk.stderr)
                c_msg = json.loads(c_blk.stderr.splitlines()[0])["error"]["message"]
                self.assertIn("Choose a distinct deployment.project_name", c_msg)
                self.assertIn(f"moving aside {sec_c_ret / 'scope-labels.yml'} clears its recorded custom claim without deleting data or volumes", c_msg)
                self.assertLess(c_msg.index("Choose a distinct deployment.project_name"), c_msg.index("moving aside"))
                self.assertNotIn("remove ", c_msg)
                (sec_c_ret / "scope-labels.yml").rename(sec_c_ret / "scope-labels.yml.old")
                # Even with a retained mega2-macos postgres volume AND remaining deploy-local.compose.yml, custom name succeeds.
                c_ok = run_seq(
                    dep_c_ret,
                    mui_yml,
                    c_mui,
                    explicit_proj="mega2",
                    retained_volumes=["mega2-macos_mega2-postgres"],
                )
                self.assertEqual(c_ok.returncode, 0, c_ok.stderr)
                self.assertIn("PROJECT=mega2\n", c_ok.stdout)
                self.assertIn(f"RUSTFS={custom_name}\n", c_ok.stdout)

            # Stock mega2-rustfs control with retained mega2-macos volume: qualified backup/distinct guidance, still safely blocked.

            @case()
            def retired_stock_recovery():
                dep_rec = root / "seq-retired-recovery"
                sec_rec = dep_rec / "secrets" / "mega2-macos"
                sec_rec.mkdir(parents=True, mode=0o700)
                (sec_rec / "deploy-local.compose.yml").write_text(
                    "services:\n  mega2:\n    environment:\n      MEGA_OCI__ENABLED: \"true\"\n",
                    encoding="utf-8",
                )
                rec_adopt = run_seq(dep_rec, sto_yml, sto_cfg)
                self.assertEqual(rec_adopt.returncode, 0, rec_adopt.stderr)
                self.assertIn("RUSTFS=mega2-rustfs\n", rec_adopt.stdout)
                rec_block1 = run_seq(dep_rec, mui_yml, mui_cfg, explicit_proj="mega2")
                self.assertEqual(rec_block1.returncode, 2, rec_block1.stderr)
                rec_msg1 = json.loads(rec_block1.stderr.splitlines()[0])["error"]["message"]
                self.assertIn("Choose a distinct deployment.project_name", rec_msg1)
                self.assertLess(rec_msg1.index("Choose a distinct deployment.project_name"), rec_msg1.index("move "))
                self.assertIn(f"move {sec_rec} outside {dep_rec / 'secrets'}/", rec_msg1)
                self.assertIn("deploy-local.compose.yml", rec_msg1)
                self.assertIn("backing up", rec_msg1)
                # Moving aside ONLY scope-labels.yml still rejects safely because deploy-local.compose.yml remains.
                (sec_rec / "scope-labels.yml").rename(sec_rec / "scope-labels.yml.old")
                rec_block2 = run_seq(dep_rec, mui_yml, mui_cfg, explicit_proj="mega2")
                self.assertEqual(rec_block2.returncode, 2, rec_block2.stderr)
                rec_msg2 = json.loads(rec_block2.stderr.splitlines()[0])["error"]["message"]
                self.assertIn(f"move {sec_rec} outside {dep_rec / 'secrets'}/", rec_msg2)
                self.assertIn("backing up", rec_msg2)
                # Option A: keeping both stacks with a distinct project_name succeeds while legacy state stays intact.
                rec_distinct = run_seq(dep_rec, mui_yml, mui_cfg, explicit_proj="mega2-ui")
                self.assertEqual(rec_distinct.returncode, 0, rec_distinct.stderr)
                self.assertIn("RUSTFS=mega2-ui-rustfs\n", rec_distinct.stdout)
                # Option B: moving the retired legacy project dir outside secrets/ still stays safely blocked while a mega2-macos volume remains.
                sec_rec.rename(dep_rec / "retired-mega2-macos")
                rec_vol_block = run_seq(
                    dep_rec,
                    mui_yml,
                    mui_cfg,
                    explicit_proj="mega2",
                    retained_volumes=["mega2-macos_mega2-postgres"],
                )
                self.assertEqual(rec_vol_block.returncode, 2, rec_vol_block.stderr)
                rec_vol_msg = json.loads(rec_vol_block.stderr.splitlines()[0])["error"]["message"]
                self.assertEqual(json.loads(rec_vol_block.stderr.splitlines()[0])["error"]["code"], "ORB_CONTAINER_CONFLICT")
                self.assertIn("Choose a distinct deployment.project_name", rec_vol_msg)
                self.assertIn("backing up", rec_vol_msg)
                # Once no legacy containers or volumes remain, moving the directory outside secrets/ unblocks explicit mega2.
                rec_unblocked = run_seq(dep_rec, mui_yml, mui_cfg, explicit_proj="mega2")
                self.assertEqual(rec_unblocked.returncode, 0, rec_unblocked.stderr)
                self.assertIn("PROJECT=mega2\n", rec_unblocked.stdout)
                self.assertIn("RUSTFS=mega2-rustfs\n", rec_unblocked.stdout)

            # Switching between two existing legacy stacks that both hold a matching claim works by moving only scope-labels.yml.

            @case()
            def switch_between_legacy_stacks():
                dep_sw = root / "seq-legacy-switch"
                sec_sw_a = dep_sw / "secrets" / "mega2-macos"
                sec_sw_b = dep_sw / "secrets" / "mega2-megaui-macos"
                sec_sw_a.mkdir(parents=True, mode=0o700)
                sec_sw_b.mkdir(parents=True, mode=0o700)
                (sec_sw_a / "deploy-local.compose.yml").write_text("services:\n  mega2:\n    environment:\n      MEGA_OCI__ENABLED: \"true\"\n", encoding="utf-8")
                (sec_sw_b / "deploy-local.compose.yml").write_text("services:\n  megaui-next:\n    environment:\n      MEGA2_LEGACY: \"1\"\n", encoding="utf-8")
                sw_a = run_seq(dep_sw, sto_yml, sto_cfg)
                self.assertEqual(sw_a.returncode, 0, sw_a.stderr)
                sw_blk = run_seq(dep_sw, mui_yml, mui_cfg, explicit_proj="mega2-megaui-macos")
                self.assertEqual(sw_blk.returncode, 2, sw_blk.stderr)
                sw_msg = json.loads(sw_blk.stderr.splitlines()[0])["error"]["message"]
                self.assertIn(f"moving aside {sec_sw_a / 'scope-labels.yml'}", sw_msg)
                (sec_sw_a / "scope-labels.yml").rename(sec_sw_a / "scope-labels.yml.old")
                sw_ok = run_seq(dep_sw, mui_yml, mui_cfg, explicit_proj="mega2-megaui-macos")
                self.assertEqual(sw_ok.returncode, 0, sw_ok.stderr)
                self.assertIn("PROJECT=mega2-megaui-macos\n", sw_ok.stdout)
                self.assertIn("RUSTFS=mega2-rustfs\n", sw_ok.stdout)

            self._run_cases(cases)


if __name__ == "__main__":
    unittest.main()
